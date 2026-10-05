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
    gripProbe: false,
    readyTimeoutMs: 90000, actionTimeoutMs: 30000,
    visualDir: null, viewportWidth: 1280, viewportHeight: 900,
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
    else if (a === '--grip-probe') out.gripProbe = true;
    else if (a === '--swiftshader') out.swiftshader = true;
    else if (a === '--ready-timeout-ms') out.readyTimeoutMs = Number(next());
    else if (a === '--action-timeout-ms') out.actionTimeoutMs = Number(next());
    else if (a === '--visual-dir') out.visualDir = next();
    else if (a === '--viewport-width') out.viewportWidth = Number(next());
    else if (a === '--viewport-height') out.viewportHeight = Number(next());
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
      arc: d.natural_wrist_arc,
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
      let mappingNotice = null;
      try {
        mappingNotice = p.mappingNoticeText
          ? p.mappingNoticeText.getAttribute('value') : null;
      } catch (e) {}
      panelState = { scheme: p.controlScheme, bindings: copy(p.controlBindings),
        draft: copy(p._mappingDraft),
        pending: !!p.controlMappingPending, mappingOpen: !!p.mappingOpen,
        mappingStatus, mappingNotice, schemeText, activeTab: p.activeTab || null,
        unconfirmed: !!p.controlMappingUnconfirmed,
        testingOpen: !!p.testingOpen, d1bOpen: !!p.d1bOpen,
        debugDiagnostics: !!p.d1bDiagnosticsEnabled };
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
  // share prefixes with mapping rows (e.g. 'Trigger ...'), so modal rows
  // are located only among the mapping group's own buttons.
  // Row model (no clutch selector): every binding row reads either
  // '<base>: <action>' or — when it holds engage — '<base> — Clutch' (no
  // colon, no action suffix). A '<base>:' prefix therefore misses the
  // holder, so also match '<base> — Clutch' for the same row.
  function mappingRowByPrefix(prefix) {
    try {
      const pel = document.querySelector('#websocket-panel');
      const p = pel && pel.components ? pel.components['websocket-panel'] : null;
      const group = p ? p.mappingGroup : null;
      if (!group) return null;
      const base = (typeof prefix === 'string' && prefix.charAt(prefix.length - 1) === ':')
        ? prefix.slice(0, -1) : null;
      const els = group.querySelectorAll('[vr-button]');
      for (let i = 0; i < els.length; i++) {
        const c = els[i].components && els[i].components['vr-button'];
        if (!c || !c.data || typeof c.data.text !== 'string') continue;
        if (c.data.text.indexOf(prefix) === 0) return els[i];
        if (base && (c.data.text === base + ' — Clutch'
          || c.data.text.indexOf(base + ' — Clutch') === 0)) return els[i];
      }
    } catch (e) {}
    return null;
  }
  // Exact-label lookup inside the mapping modal (Apply/Back). Global lookup
  // cannot be used: the hidden keypad owns its own 'Apply' earlier in
  // document order, so a global exact search would press the wrong button.
  function mappingButtonByLabel(label) {
    try {
      const pel = document.querySelector('#websocket-panel');
      const p = pel && pel.components ? pel.components['websocket-panel'] : null;
      const group = p ? p.mappingGroup : null;
      if (!group) return null;
      const els = group.querySelectorAll('[vr-button]');
      for (let i = 0; i < els.length; i++) {
        const c = els[i].components && els[i].components['vr-button'];
        if (c && c.data && c.data.text === label) return els[i];
      }
    } catch (e) {}
    return null;
  }
  // Exact-label lookup inside the Debug Testing tab group. Testing is a
  // top-level tab (no General entry, no modal): the embedded Teleop Trace
  // rows, the live performance section, and the Diagnostic Capture pair all
  // live in the Testing group. 'trace' stays a legacy alias for the Testing
  // group so older callers keep resolving the embedded trace rows. Only a
  // VISIBLE button is ever returned.
  function testingButtonByLabel(label, group) {
    try {
      const pel = document.querySelector('#websocket-panel');
      const p = pel && pel.components ? pel.components['websocket-panel'] : null;
      if (!p) return null;
      const groups = group === 'general' ? [p.generalGroup]
        : group === 'testing' ? [p.testingGroup]
        : group === 'trace' ? [p.testingGroup]
        : [p.testingGroup, p.generalGroup];
      const visOn = (el) => {
        let cur = el;
        while (cur) {
          try {
            if (cur.getAttribute && cur.getAttribute('visible') === false) return false;
          } catch (e) { return false; }
          cur = cur.parentElement;
        }
        return true;
      };
      for (const g of groups) {
        if (!g) continue;
        const els = g.querySelectorAll('[vr-button]');
        for (let i = 0; i < els.length; i++) {
          const c = els[i].components && els[i].components['vr-button'];
          if (c && c.data && c.data.text === label && visOn(els[i])) return els[i];
        }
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
  function pressEl(btn, label, opts, finish) {
    opts = opts || {};
    const hand = opts.hand || 'right';
    const pressValue = opts.pressValue === undefined ? 0.7 : opts.pressValue;
    const holdMs = opts.holdMs === undefined ? 150 : opts.holdMs;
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
  }

  function pointAndClick(label, opts) {
    return new Promise((resolve) => {
      opts = opts || {};
      const hand = opts.hand || 'right';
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
      pressEl(btn, label, opts, finish);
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
      // Grip accepts booleans (pressed) AND numeric analog values
      // (button[1] value, pressed = value > 0.5, exactly like the trigger
      // path): the analog sweep phases drive raw squeeze values through
      // here. Out-of-range numerics pass through untouched so the
      // production sanitizer band can neutralize them (malformed => 0.5).
      if (spec.grip !== undefined) setBtn(st, 1, spec.grip);
      if (spec.stickClick !== undefined) setBtn(st, 3, !!spec.stickClick);
      if (spec.primary !== undefined) setBtn(st, 4, !!spec.primary);
      if (spec.secondary !== undefined) setBtn(st, 5, !!spec.secondary);
      if (typeof spec.stickX === 'number') st.axes[0] = spec.stickX;
      if (typeof spec.stickY === 'number') st.axes[1] = spec.stickY;
      return readState();
    },
    setGripAnalog(hand, value) {
      // Value-only write to fake gamepad button[1]: sets the squeeze
      // sensor value while preserving the pressed flag (and the event-path
      // gripPressed state). Lets the Grip=Clutch no-leakage sweep vary the
      // analog source while the engage hold stays genuinely held — the
      // production debounce would otherwise release the hold whenever the
      // value reads released, exactly like real hardware. Synthetic
      // pressed/value decoupling by design; the resolver under test reads
      // the value only when grip holds gripper_analog.
      install(hand);
      const st = ensureFake(hand);
      const pressed = !!(st.buttons[1] && st.buttons[1].pressed);
      st.buttons[1] = { pressed, value, touched: pressed };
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
    uiHoldStart(label, opts) {
      // Persistent UI press hold: hover + trigger press HELD with no
      // release, so the manager interaction stays genuinely active across a
      // caller-owned window (unlike pointAndClick's ~150ms pulse). Same real
      // ray/trigger path as pressEl (intersect + triggerchanged 0 to clear
      // the held-on-entry guard, then the press). Caller must uiHoldEnd().
      // While held, uiHoldStream() can emit redundant trigger events on the
      // real path. Reuses pressEl's event shapes; only the hold duration is
      // caller-controlled.
      return new Promise((resolve) => {
        opts = opts || {};
        const hand = opts.hand || 'right';
        const usePrefix = !!opts.prefix;
        const pressValue = opts.pressValue === undefined ? 0.7 : opts.pressValue;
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
        if (api._uiHold) {
          finish({ ok: false, error: 'a UI hold is already active' });
          return;
        }
        refreshRaycasters();
        const hel = handEl(hand);
        const st = ensureFake(hand);
        const prevTrig = st.buttons[0].value;
        const out = { ok: true, label, fired: false, prevTrig };
        const onAction = () => { out.fired = true; };
        try {
          btn.emit('raycaster-intersected', { el: hel });
          btn.addEventListener('button-action', onAction);
          setBtn(st, 0, 0);
          hel.emit('triggerchanged', { value: 0 });
          setBtn(st, 0, pressValue);
          hel.emit('triggerchanged', { value: pressValue });
          out.pressState = readState();
          out.pressSeq = out.pressState.sequence;
          try {
            out.uiActive = window.webSocketManager
              && typeof window.webSocketManager.hasActiveUiButtonInteraction === 'function'
              ? window.webSocketManager.hasActiveUiButtonInteraction() : null;
          } catch (e2) { out.uiActive = null; }
          // Latch ONLY when the interaction genuinely began. A disabled or
          // hidden row (or any swallowed press) reports uiActive!==true, and
          // latching a dead hold poisons every later hold with 'a UI hold is
          // already active'. On failure take the real cancel path (ray leaves
          // while pressed: no action) and restore the trigger, so neither a
          // manager entry nor a held fake trigger lingers. Never leave a latch.
          if (out.uiActive !== true) {
            try { btn.removeEventListener('button-action', onAction); } catch (e2) {}
            try { btn.emit('raycaster-intersected-cleared', { el: hel }); } catch (e3) {}
            try { hel.emit('triggerchanged', { value: 0 }); } catch (e4) {}
            try { setBtn(st, 0, prevTrig); } catch (e5) {}
            out.ok = false;
            out.error = 'UI hold never became active (uiActive='
              + JSON.stringify(out.uiActive) + ')';
            finish(out);
            return;
          }
          api._uiHold = { btn, hel, st, prevTrig, onAction, label };
          finish(out);
        } catch (e) {
          try { btn.removeEventListener('button-action', onAction); } catch (e2) {}
          try { btn.emit('raycaster-intersected-cleared', { el: hel }); } catch (e3) {}
          finish({ ok: false, error: 'hold start failed: ' + e.message });
        }
      });
    },
    uiHoldStream(value) {
      // Redundant trigger event on the real path while a UI hold is active.
      try {
        const hold = api._uiHold;
        if (!hold) return { ok: false, error: 'no active UI hold' };
        setBtn(hold.st, 0, value);
        hold.hel.emit('triggerchanged', { value });
        return { ok: true, state: readState() };
      } catch (e) { return { ok: false, error: String(e && e.message) }; }
    },
    uiHoldEnd(opts) {
      // Release the held UI press and clear the hover. Restores the pre-hold
      // trigger value. Default releases in place (fires the button action
      // through the real path); {cancel:true} takes the real cancel path
      // instead (ray leaves while pressed: user drags off the button), which
      // ends the interaction with NO action, NO disarm, and NO settings
      // send. The interaction was genuinely active until either release.
      opts = opts || {};
      const cancel = !!opts.cancel;
      try {
        const hold = api._uiHold;
        api._uiHold = null;
        if (!hold) return { ok: false, error: 'no active UI hold' };
        const out = { ok: true, label: hold.label, fired: false, cancelled: cancel };
        try {
          if (cancel) {
            try { hold.btn.emit('raycaster-intersected-cleared', { el: hold.hel }); } catch (e0) {}
          }
          hold.hel.emit('triggerchanged', { value: 0 });
          setBtn(hold.st, 0, hold.prevTrig);
          out.releaseState = readState();
          try {
            out.uiActive = window.webSocketManager
              && typeof window.webSocketManager.hasActiveUiButtonInteraction === 'function'
              ? window.webSocketManager.hasActiveUiButtonInteraction() : null;
          } catch (e2) { out.uiActive = null; }
          if (!cancel) {
            try { hold.btn.emit('raycaster-intersected-cleared', { el: hold.hel }); } catch (e3) {}
          }
        } catch (e) {
          out.ok = false;
          out.error = 'hold release failed: ' + e.message;
        }
        try { hold.btn.removeEventListener('button-action', hold.onAction); } catch (e) {}
        return out;
      } catch (e) { return { ok: false, error: String(e && e.message) }; }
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
    clickMappingButton: (label, holdMs) => {
      // Exact-label press on a button INSIDE the mapping modal (Apply /
      // Back), driven through the same real ray/trigger path. Global lookup
      // is wrong here: the hidden keypad owns its own 'Apply' earlier in
      // document order.
      const b = mappingButtonByLabel(label);
      if (!b) return Promise.resolve({ ok: false, error: 'mapping modal button not found: ' + label });
      try { install('right'); } catch (e) {
        return Promise.resolve({ ok: false, error: 'install failed: ' + e.message });
      }
      return new Promise((resolve) => { pressEl(b, label, { holdMs }, resolve); });
    },
    clickTestingButton(label, group, holdMs) {
      // Exact-label press on a Debug Testing/Trace button through the same
      // real ray/trigger path. A hidden button is never matched and a
      // disabled press is swallowed by vr-button (fired:false), so either
      // case fails loudly instead of silently desyncing the page.
      try { install('right'); } catch (e) {
        return Promise.resolve({ ok: false, error: 'install failed: ' + e.message });
      }
      const b = testingButtonByLabel(label, group);
      if (!b) return Promise.resolve({ ok: false, error: 'testing button not found: ' + label });
      return new Promise((resolve) => { pressEl(b, label, { holdMs: holdMs || 150 }, resolve); });
    },
    // testingInventory: Debug flag + Testing-tab button labels with
    // visibility/disabled bits (read-only DOM probe; never mutates state).
    // Testing is a top-level tab: the probe covers the tab button plus the
    // embedded trace + capture rows inside the Testing group.
    testingInventory() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p) return { error: 'no panel component' };
        const visOn = (el) => {
          let cur = el;
          while (cur) {
            try {
              if (cur.getAttribute && cur.getAttribute('visible') === false) return false;
            } catch (e) { return false; }
            cur = cur.parentElement;
          }
          return true;
        };
        const buttons = [];
        if (p.tabTestingButton) {
          const c = p.tabTestingButton.components && p.tabTestingButton.components['vr-button'];
          buttons.push({ group: 'tabs', label: c && c.data ? c.data.text : null,
            visible: visOn(p.tabTestingButton), disabled: !!(c && c.data && c.data.disabled) });
        }
        for (const [group, el] of [['testing', p.d1bStartButton], ['testing', p.d1bStopButton],
            ['testing', p.d1bSavePcButton], ['testing', p.d1bDownloadButton],
            ['testing', p.testingCaptureStartButton], ['testing', p.testingCaptureStopButton]]) {
          if (!el) continue;
          const c = el.components && el.components['vr-button'];
          buttons.push({ group, label: c && c.data ? c.data.text : null,
            visible: visOn(el), disabled: !!(c && c.data && c.data.disabled) });
        }
        const yOfInv = (el) => {
          try {
            const v = el && el.getAttribute ? el.getAttribute('position') : null;
            if (!v) return null;
            if (typeof v === 'string') {
              const parts = v.split(' ');
              return parts.length === 3 ? Number(parts[1]) : null;
            }
            return (typeof v.y === 'number') ? v.y : null;
          } catch (e) { return null; }
        };
        const valOfInv = (el) => {
          try { return el ? el.getAttribute('value') : null; } catch (e) { return null; }
        };
        const wrapOfInv = (el, fallback) => {
          try {
            const w = el ? el.getAttribute('wrap-count') : null;
            const n = Number(w);
            return Number.isFinite(n) && n > 0 ? n : fallback;
          } catch (e) { return fallback; }
        };
        const linesOfInv = (value, wrap) => {
          const s = String(value == null ? '' : value);
          if (!s) return 0;
          return Math.max(1, Math.ceil(s.length / wrap));
        };
        const invGeometry = { tabBottom: 0.192, entities: [] };
        try {
          const pushInvText = (name, el, half, lineH, wrapFallback) => {
            if (!el) return;
            const y = yOfInv(el);
            if (y === null || !Number.isFinite(y)) return;
            const v = valOfInv(el);
            const wrap = wrapOfInv(el, wrapFallback || 42);
            const lines = v ? linesOfInv(v, wrap) : 1;
            invGeometry.entities.push({ name, y, half, lineH, wrap, lines,
              top: y + half, bottom: y - (Math.max(1, lines) - 1) * lineH - half, value: v });
          };
          const pushInvButton = (name, el) => {
            if (!el) return;
            const y = yOfInv(el);
            if (y === null || !Number.isFinite(y)) return;
            invGeometry.entities.push({ name, y, half: 0.033, lines: 1, top: y + 0.033, bottom: y - 0.033 });
          };
          pushInvText('testingTitle', p.testingTitleText, 0.02, 0.040, 42);
          pushInvText('traceStatus', p.d1bStatusText, 0.02, 0.040, 42);
          pushInvButton('traceStart', p.d1bStartButton);
          pushInvButton('traceStop', p.d1bStopButton);
          pushInvButton('traceSavePc', p.d1bSavePcButton);
          pushInvButton('traceDownload', p.d1bDownloadButton);
          pushInvText('perfStatus', p.testingPerfStatusText, 0.02, 0.040, 42);
          try {
            for (const key of (p.testingPerfMetricKeys || [])) {
              pushInvText('perfRowValue:' + key,
                p.testingPerfRowValues ? p.testingPerfRowValues[key] : null, 0.012, 0.032, 20);
            }
          } catch (e) {}
          pushInvText('captureStatus', p.testingCaptureStatusText, 0.02, 0.040, 42);
          pushInvText('captureName', p.testingCaptureNameText, 0.02, 0.040, 42);
          pushInvButton('captureStart', p.testingCaptureStartButton);
          pushInvButton('captureStop', p.testingCaptureStopButton);
          invGeometry.titleY = yOfInv(p.testingTitleText);
        } catch (e) {}
        return { debug: !!p.d1bDiagnosticsEnabled,
          activeTab: p.activeTab || null,
          testingOpen: (p.activeTab || null) === 'testing', d1bOpen: false,
          tabPresent: !!p.tabTestingButton,
          entryPresent: false, buttons, geometry: invGeometry };
      } catch (e) { return { error: String(e && e.message) }; }
    },
    // testingStatus: Testing-tab state + embedded trace status/save-result
    // + live performance values + capture status (read-only DOM probe;
    // never mutates state).
    testingStatus() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p) return { error: 'no panel component' };
        const valOf = (el) => {
          try { return el ? el.getAttribute('value') : null; } catch (e) { return null; }
        };
        const disOf = (el) => {
          try {
            const c = el && el.components ? el.components['vr-button'] : null;
            return !!(c && c.data && c.data.disabled);
          } catch (e) { return null; }
        };
        const yOf2 = (el) => {
          try {
            const v = el && el.getAttribute ? el.getAttribute('position') : null;
            if (!v) return null;
            if (typeof v === 'string') {
              const parts = v.split(' ');
              return parts.length === 3 ? Number(parts[1]) : null;
            }
            return (typeof v.y === 'number') ? v.y : null;
          } catch (e) { return null; }
        };
        const xOf2 = (el) => {
          try {
            const v = el && el.getAttribute ? el.getAttribute('position') : null;
            if (!v) return null;
            if (typeof v === 'string') {
              const parts = v.split(' ');
              return parts.length === 3 ? Number(parts[0]) : null;
            }
            return (typeof v.x === 'number') ? v.x : null;
          } catch (e) { return null; }
        };
        const wrapOf = (el, fallback) => {
          try {
            const w = el ? el.getAttribute('wrap-count') : null;
            const n = Number(w);
            return Number.isFinite(n) && n > 0 ? n : fallback;
          } catch (e) { return fallback; }
        };
        const widthOf = (el, fallback) => {
          try {
            const w = el ? el.getAttribute('width') : null;
            const n = Number(w);
            return Number.isFinite(n) ? n : fallback;
          } catch (e) { return fallback; }
        };
        const linesOf = (value, wrap) => {
          const s = String(value == null ? '' : value);
          if (!s) return 0;
          return Math.max(1, Math.ceil(s.length / wrap));
        };
        const geomText = (name, el, half, lineH, wrapFallback) => {
          if (!el) return null;
          const y = yOf2(el);
          const v = valOf(el);
          const wrap = wrapOf(el, wrapFallback || 42);
          const width = widthOf(el, 0.7912);
          const lines = v ? linesOf(v, wrap) : 1;
          if (y === null || !Number.isFinite(y)) return { name, y: null };
          return { name, y, x: xOf2(el), half, lineH, wrap, width,
            lines, top: y + half, bottom: y - (Math.max(1, lines) - 1) * lineH - half,
            value: v };
        };
        const geomButton = (name, el) => {
          if (!el) return null;
          const y = yOf2(el);
          if (y === null || !Number.isFinite(y)) return { name, y: null };
          let label = null;
          try {
            const c = el.components ? el.components['vr-button'] : null;
            label = c && c.data ? c.data.text : null;
          } catch (e) {}
          return { name, y, x: xOf2(el), half: 0.033, lines: 1,
            top: y + 0.033, bottom: y - 0.033, label };
        };
        const perfRows = [];
        try {
          const keys = (p.testingPerfMetricKeys || []);
          for (const key of keys) {
            const lab = p.testingPerfRowLabels ? p.testingPerfRowLabels[key] : null;
            const val = p.testingPerfRowValues ? p.testingPerfRowValues[key] : null;
            perfRows.push({ key, label: valOf(lab), value: valOf(val),
              labelY: yOf2(lab), valueY: yOf2(val),
              labelX: xOf2(lab), valueX: xOf2(val) });
          }
        } catch (e) {}
        const perfStatusVal = valOf(p.testingPerfStatusText);
        const geometry = { tabBottom: 0.192, entities: [] };
        try {
          const push = (g) => { if (g) geometry.entities.push(g); };
          push(geomText('testingTitle', p.testingTitleText, 0.02, 0.040, 42));
          push(geomText('traceTitle', p.d1bTitleText, 0.02, 0.040, 42));
          push(geomText('traceStatus', p.d1bStatusText, 0.02, 0.040, 42));
          push(Object.assign(geomText('traceSave', p.d1bSaveResultText, 0.02, 0.040, 42) || {}, { reservedLines: 2 }));
          push(geomButton('traceStart', p.d1bStartButton));
          push(geomButton('traceStop', p.d1bStopButton));
          push(geomButton('traceSavePc', p.d1bSavePcButton));
          push(geomButton('traceDownload', p.d1bDownloadButton));
          push(geomText('traceHelp', p.d1bHelpText, 0.02, 0.040, 42));
          push(geomText('perfLabel', p.testingPerfLabel, 0.02, 0.040, 42));
          push(geomText('perfStatus', p.testingPerfStatusText, 0.02, 0.040, 42));
          try {
            const keys = (p.testingPerfMetricKeys || []);
            for (const key of keys) {
              push(geomText('perfRowLabel:' + key,
                p.testingPerfRowLabels ? p.testingPerfRowLabels[key] : null, 0.012, 0.032, 20));
              push(geomText('perfRowValue:' + key,
                p.testingPerfRowValues ? p.testingPerfRowValues[key] : null, 0.012, 0.032, 20));
            }
          } catch (e) {}
          push(geomText('captureLabel', p.testingCaptureLabel, 0.02, 0.040, 42));
          push(geomText('captureStatus', p.testingCaptureStatusText, 0.02, 0.040, 42));
          push(geomText('captureName', p.testingCaptureNameText, 0.02, 0.040, 42));
          push(geomButton('captureStart', p.testingCaptureStartButton));
          push(geomButton('captureStop', p.testingCaptureStopButton));
          push(geomText('captureHelp', p.testingCaptureHelpText, 0.02, 0.040, 42));
          try {
            geometry.titleY = yOf2(p.testingTitleText);
            geometry.dividerY = yOf2(p.testingDivider);
            geometry.panelHeight = Number(p.panel ? p.panel.getAttribute('height') : NaN);
          } catch (e) {}
        } catch (e) {}
        return { debug: !!p.d1bDiagnosticsEnabled,
          testingOpen: (p.activeTab || null) === 'testing', d1bOpen: false,
          activeTab: p.activeTab || null,
          recording: !!p.d1bCaptureRecording,
          status: valOf(p.d1bStatusText),
          saveResult: valOf(p.d1bSaveResultText),
          perf: perfStatusVal,
          perfStatus: perfStatusVal,
          perfRows,
          captureStatus: valOf(p.testingCaptureStatusText),
          captureName: valOf(p.testingCaptureNameText),
          startDisabled: disOf(p.d1bStartButton),
          stopDisabled: disOf(p.d1bStopButton),
          saveDisabled: disOf(p.d1bSavePcButton),
          downloadDisabled: disOf(p.d1bDownloadButton),
          captureStartDisabled: disOf(p.testingCaptureStartButton),
          captureStopDisabled: disOf(p.testingCaptureStopButton),
          geometry };
      } catch (e) { return { error: String(e && e.message) }; }
    },
    // clampAudit: unified Movement Clamps row label + both Custom rows'
    // visibility (read-only DOM probe; never mutates state). The shared row
    // reads 'Movement Clamps: <Off|Low|Medium|High|Custom|Mixed>'; the Joint
    // / EE custom rows are visible only while either field is Custom.
    // Per-entity position.y/height geometry (buttons half-height 0.033,
    // help/precision text half-height 0.020) rides along in 'geometry' so
    // the suite can gate the Custom-stack adjacencies without a second
    // round-trip.
    clampAudit() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p) return { error: 'no panel component' };
        const textOf = (el) => {
          try {
            const c = el && el.components ? el.components['vr-button'] : null;
            return (c && c.data && typeof c.data.text === 'string') ? c.data.text : null;
          } catch (e) { return null; }
        };
        const visOf = (el) => {
          try {
            let cur = el;
            while (cur) {
              if (cur.getAttribute && cur.getAttribute('visible') === false) return false;
              cur = cur.parentElement;
            }
            return true;
          } catch (e) { return null; }
        };
        const yOf = (el) => {
          try {
            const v = el && el.getAttribute ? el.getAttribute('position') : null;
            if (!v) return null;
            if (typeof v === 'string') {
              const parts = v.split(' ');
              return parts.length === 3 ? Number(parts[1]) : null;
            }
            return (typeof v.y === 'number') ? v.y : null;
          } catch (e) { return null; }
        };
        const geomButton = (name, el) => {
          const y = yOf(el);
          if (y === null || !Number.isFinite(y)) return { name, y: null };
          return { name, y, half: 0.033, height: 0.066, lines: 1,
            top: y + 0.033, bottom: y - 0.033, visible: visOf(el) };
        };
        const geomText = (name, el) => {
          const y = yOf(el);
          if (y === null || !Number.isFinite(y)) return { name, y: null };
          let value = null;
          try { value = el ? el.getAttribute('value') : null; } catch (e) {}
          return { name, y, half: 0.020, height: 0.040, lines: 1,
            top: y + 0.020, bottom: y - 0.020, visible: visOf(el), value };
        };
        const clampGeom = (el, half) => {
          const y = yOf(el);
          return (y === null || !Number.isFinite(y)) ? null : { y, height: half * 2 };
        };
        const jointGeom = clampGeom(p.jointCustomButton, 0.033);
        const eeGeom = clampGeom(p.endEffectorCustomButton, 0.033);
        const schemeGeom = clampGeom(p.controlSchemeButton, 0.033);
        const navGeom = clampGeom(p.mappingNavButton, 0.033);
        const helpGeom = [p.customHelpLine1, p.customHelpLine2, p.customHelpLine3]
          .map((el) => clampGeom(el, 0.020));
        const precGeom = clampGeom(p.precisionStatusText, 0.020);
        let panelHeight = null;
        try { panelHeight = Number(p.panel ? p.panel.getAttribute('height') : NaN); } catch (e) {}
        const geometry = { panelHeight, entities: [] };
        try {
          const push = (g) => { if (g && g.y !== null) geometry.entities.push(g); };
          push(geomButton('jointCustom', p.jointCustomButton));
          push(geomButton('endEffectorCustom', p.endEffectorCustomButton));
          push(geomButton('controlScheme', p.controlSchemeButton));
          push(geomButton('mappingNav', p.mappingNavButton));
          push(geomText('help1', p.customHelpLine1));
          push(geomText('help2', p.customHelpLine2));
          push(geomText('help3', p.customHelpLine3));
          push(geomText('precision', p.precisionStatusText));
        } catch (e) {}
        return { activeTab: p.activeTab || null,
          clampLabel: textOf(p.movementClampsButton),
          jointMode: p.jointClampMode || null,
          eeMode: p.endEffectorClampMode || null,
          scheme: p.controlScheme || null,
          jointCustomText: textOf(p.jointCustomButton),
          jointCustomVisible: visOf(p.jointCustomButton),
          eeCustomText: textOf(p.endEffectorCustomButton),
          eeCustomVisible: visOf(p.endEffectorCustomButton),
          jointCustom: jointGeom, endEffectorCustom: eeGeom,
          controlScheme: schemeGeom, mappingNav: navGeom,
          help: helpGeom, precision: precGeom, panelHeight, geometry };
      } catch (e) { return { error: String(e && e.message) }; }
    },
    // Wrap the nav/open path AFTER the component init ran (TELEOP_API_SRC
    // evaluates post-load): records onMappingNavAction invocations,
    // _openMapping entry/exit with mappingOpen before/after, and every
    // mappingOpen false-transition with a stack-ish tag. Attributes a
    // fired-but-unopened nav press. Never alters behavior (calls through).
    navWrap() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p || p.__teleopNavWrapped) return !!p;
        p.__teleopNavWrapped = true;
        window.__teleopNavLog = [];
        // Document-capturing button-action logger: bubble=false emissions
        // still traverse the CAPTURE phase, so every in-scene button fire
        // is recorded with its target label regardless of which element a
        // particular subscription lives on.
        try {
          const navEl = p.mappingNavButton || null;
          window.__teleopNavEl = navEl || null;
          document.addEventListener('button-action', function (e) {
            try {
              const tgt = (e && e.target) || null;
              const comp = tgt && tgt.components ? tgt.components['vr-button'] : null;
              window.__teleopNavLog.push({ t: Date.now(), ev: 'action-emitted',
                targetText: comp && comp.data ? String(comp.data.text) : null,
                isNavEl: !!navEl && tgt === navEl });
              if (window.__teleopNavLog.length > 80) window.__teleopNavLog.shift();
            } catch (err) {}
          }, true);
        } catch (e) {}
        const push = (rec) => {
          try {
            window.__teleopNavLog.push(Object.assign({ t: Date.now() }, rec));
            if (window.__teleopNavLog.length > 60) window.__teleopNavLog.shift();
          } catch (e) {}
        };
        const origNav = p.onMappingNavAction.bind(p);
        p.onMappingNavAction = function (event) {
          push({ ev: 'nav-action', mappingOpenBefore: !!p.mappingOpen,
            activeTab: p.activeTab || null });
          let out;
          try { out = origNav(event); }
          finally {
            push({ ev: 'nav-action-done', mappingOpenAfter: !!p.mappingOpen,
              hasDraft: !!p._mappingDraft });
          }
          return out;
        };
        const origOpen = p._openMapping.bind(p);
        p._openMapping = function () {
          push({ ev: 'open-entry', mappingOpenBefore: !!p.mappingOpen });
          const out = origOpen();
          push({ ev: 'open-exit', mappingOpenAfter: !!p.mappingOpen,
            hasDraft: !!p._mappingDraft });
          return out;
        };
        return true;
      } catch (e) { return false; }
    },
    navLog() {
      try { return (window.__teleopNavLog || []).slice(-30); }
      catch (e) { return [{ error: String(e && e.message) }]; }
    },
    // Wrap the panel connection observer AFTER the component init ran
    // (TELEOP_API_SRC evaluates post-load): records status emissions for
    // discard attribution. Never alters behavior (calls through).
    connWrap() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p || p.__teleopConnWrapped) return !!p;
        p.__teleopConnWrapped = true;
        window.__teleopConnLog = [];
        const orig = p.onConnectionChange.bind(p);
        p.onConnectionChange = function (status) {
          try {
            window.__teleopConnLog.push({ t: Date.now(), status: String(status),
              mappingOpen: !!p.mappingOpen, hadDraft: !!p._mappingDraft });
            if (window.__teleopConnLog.length > 60) window.__teleopConnLog.shift();
          } catch (e) {}
          return orig(status);
        };
        return true;
      } catch (e) { return false; }
    },
    listenerCounts() { return copy(window.__teleopCounts); },
    timerCounts() {
      const c = window.__teleopCounts || {};
      return { timeouts: c.timeouts || 0, intervals: c.intervals || 0 };
    },
    // Mapping-UX audits (read-only DOM probes; never mutate state).
    // navAudit: exactly one 'Custom Controller Mapping  >' nav entry
    // scene-wide, zero 'Edit Mapping' texts (the old Custom-only row is
    // removed), and zero 'Teleoperation' texts (the Quest title is removed).
    navAudit() {
      try {
        const els = document.querySelectorAll('[vr-button]');
        let nav = 0;
        let editHits = [];
        let teleopHits = [];
        const texts = [];
        try {
          const all = document.querySelectorAll('a-text, a-entity[text]');
          for (let i = 0; i < all.length; i++) {
            try {
              const v = all[i].getAttribute('value');
              if (typeof v === 'string' && v) texts.push(v);
            } catch (e) {}
          }
        } catch (e) {}
        for (let i = 0; i < els.length; i++) {
          const c = els[i].components && els[i].components['vr-button'];
          const text = (c && c.data && typeof c.data.text === 'string') ? c.data.text : '';
          if (text === 'Custom Controller Mapping  >') nav += 1;
          if (text.indexOf('Edit Mapping') !== -1) editHits.push(text);
          if (text.indexOf('Teleoperation') !== -1) teleopHits.push(text);
        }
        for (const t of texts) {
          if (String(t).indexOf('Teleoperation') !== -1) teleopHits.push(String(t));
        }
        return { navCount: nav, editMappingHits: editHits.slice(0, 8),
          teleopHits: teleopHits.slice(0, 8) };
      } catch (e) { return { error: String(e && e.message) }; }
    },
    // mappingApplyState: read-only Apply affordance + mapping lines. Apply is
    // disabled (greyed, non-interactive) while the open draft is invalid
    // (0 or 2+ Clutches); it stays enabled while only amber warnings (extra
    // holders of a non-Clutch action, mixed analog+button) are present.
    mappingApplyState() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p) return { error: 'no panel component' };
        const btn = p.mappingApplyButton;
        const comp = btn && btn.components ? btn.components['vr-button'] : null;
        let visible = true;
        try { visible = !btn || btn.getAttribute('visible') !== false; } catch (e) { visible = true; }
        const colorOf = (el) => {
          try { return el ? el.getAttribute('color') : null; } catch (e) { return null; }
        };
        const valOf = (el) => {
          try { return el ? el.getAttribute('value') : null; } catch (e) { return null; }
        };
        return {
          label: comp && comp.data ? comp.data.text : null,
          disabled: !!(comp && comp.data && comp.data.disabled),
          visible,
          status: valOf(p.mappingStatusText),
          statusColor: colorOf(p.mappingStatusText),
          notice: valOf(p.mappingNoticeText),
          noticeColor: colorOf(p.mappingNoticeText),
        };
      } catch (e) { return { error: String(e && e.message) }; }
    },
    // editorRows: every vr-button text inside the mapping modal group, plus
    // the visible subset (all 6 rows stay visible in every draft).
    editorRows() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        const group = p ? p.mappingGroup : null;
        if (!group) return { open: !! (p && p.mappingOpen), rows: null, visible: null };
        const els = group.querySelectorAll('[vr-button]');
        const rows = [];
        const visible = [];
        for (let i = 0; i < els.length; i++) {
          const c = els[i].components && els[i].components['vr-button'];
          if (c && c.data && typeof c.data.text === 'string') {
            rows.push(c.data.text);
            let vis = true;
            try { vis = els[i].getAttribute('visible') !== false; } catch (e) { vis = true; }
            if (vis) visible.push(c.data.text);
          }
        }
        return { open: !!(p && p.mappingOpen), rows, visible };
      } catch (e) { return { error: String(e && e.message) }; }
    },
  // layoutAudit: concise-text lengths + entity Y positions for the mapping
  // modal (title / 6 input rows / dynamic notice-status-Apply-Back seating +
  // row overlap/clipping check). Row model: title 0.08, inputs from 0.015 at
  // the standard cadence, then the dynamic notice/status/Apply/Back seats.
  layoutAudit() {
    try {
      const pel = document.querySelector('#websocket-panel');
      const p = pel && pel.components ? pel.components['websocket-panel'] : null;
      if (!p) return { error: 'no panel component' };
      const yOf = (el) => {
        try {
          const v = el && el.getAttribute ? el.getAttribute('position') : null;
          if (!v) return null;
          if (typeof v === 'string') {
            const parts = v.split(' ');
            return parts.length === 3 ? Number(parts[1]) : null;
          }
          return (typeof v.y === 'number') ? v.y : null;
        } catch (e) { return null; }
      };
      const textOf = (el) => {
        try {
          const c = el && el.components ? el.components['vr-button'] : null;
          return (c && c.data && typeof c.data.text === 'string') ? c.data.text : null;
        } catch (e) { return null; }
      };
      const rows = [];
      const order = (p.mappingInputOrder || []);
      for (const input of order) {
        const b = p.mappingButtonByInput ? p.mappingButtonByInput[input] : null;
        let vis = true;
        try { vis = !b || b.getAttribute('visible') !== false; } catch (e) { vis = true; }
        rows.push({ input, label: textOf(b), y: yOf(b), visible: vis });
      }
      const valOf = (el) => {
        try { return el ? el.getAttribute('value') : null; } catch (e) { return null; }
      };
      const colorOf = (el) => {
        try { return el ? el.getAttribute('color') : null; } catch (e) { return null; }
      };
      const titleValOf = (el) => {
        // The mapping title is a vr-button-styled text row; read either its
        // button text or its raw value attribute.
        const t = textOf(el);
        if (t !== null) return t;
        return valOf(el);
      };
      const applyComp = p.mappingApplyButton && p.mappingApplyButton.components
        ? p.mappingApplyButton.components['vr-button'] : null;
      return {
        open: !!p.mappingOpen,
        title: titleValOf(p.mappingTitleText), titleY: yOf(p.mappingTitleText),
        rows,
        notice: valOf(p.mappingNoticeText), noticeY: yOf(p.mappingNoticeText),
        noticeColor: colorOf(p.mappingNoticeText),
        status: valOf(p.mappingStatusText), statusY: yOf(p.mappingStatusText),
        statusColor: colorOf(p.mappingStatusText),
        apply: textOf(p.mappingApplyButton), applyY: yOf(p.mappingApplyButton),
        applyDisabled: !!(applyComp && applyComp.data && applyComp.data.disabled),
        back: textOf(p.mappingBackButton), backY: yOf(p.mappingBackButton),
      };
    } catch (e) { return { error: String(e && e.message) }; }
  },
    // Visual inspection metadata for the rendered production panel.  A-Frame
    // entities do not have useful CSS layout boxes, so retain both their
    // semantic world position and the DOM/computed-style evidence available
    // from the real page.  This intentionally describes important controls,
    // not the entire scene or a test-only replica.
    visualAudit() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        if (!p) return { error: 'no panel component', warnings: ['panel missing'] };
        const visible = (el) => {
          if (!el) return false;
          try {
            let cur = el;
            while (cur) {
              if (cur.getAttribute && cur.getAttribute('visible') === false) return false;
              cur = cur.parentElement;
            }
            return true;
          } catch (e) { return false; }
        };
        const number = (value) => Number.isFinite(Number(value)) ? Number(value) : null;
        const position = (el) => {
          try {
            const raw = el && el.getAttribute ? el.getAttribute('position') : null;
            if (typeof raw === 'string') {
              const bits = raw.trim().split(/\s+/).map(Number);
              return bits.length === 3 && bits.every(Number.isFinite)
                ? { x: bits[0], y: bits[1], z: bits[2] } : null;
            }
            return raw && Number.isFinite(raw.x) && Number.isFinite(raw.y)
              ? { x: number(raw.x), y: number(raw.y), z: number(raw.z) } : null;
          } catch (e) { return null; }
        };
        const style = (el) => {
          try {
            const css = getComputedStyle(el);
            const mat = el.components && el.components.material
              ? el.components.material.material : null;
            return {
              display: css.display, visibility: css.visibility,
              opacity: css.opacity, color: css.color,
              backgroundColor: css.backgroundColor,
              materialColor: mat && mat.color ? '#' + mat.color.getHexString() : null,
              materialOpacity: mat && Number.isFinite(mat.opacity) ? mat.opacity : null,
            };
          } catch (e) { return {}; }
        };
        const rect = (el) => {
          try {
            const r = el.getBoundingClientRect();
            return { x: r.x, y: r.y, width: r.width, height: r.height,
              right: r.right, bottom: r.bottom };
          } catch (e) { return null; }
        };
        const worldBounds = (el) => {
          try {
            if (!el || !el.object3D || !window.THREE) return null;
            const box = new THREE.Box3().setFromObject(el.object3D);
            if (box.isEmpty()) return null;
            const point = (v) => ({ x: v.x, y: v.y, z: v.z });
            return { min: point(box.min), max: point(box.max) };
          } catch (e) { return null; }
        };
        const projectedBounds = (el) => {
          try {
            const scene = document.querySelector('a-scene');
            const camera = scene && scene.camera;
            const bounds = worldBounds(el);
            if (!camera || !bounds || !window.THREE) return null;
            const points = [];
            for (const x of [bounds.min.x, bounds.max.x])
              for (const y of [bounds.min.y, bounds.max.y])
                for (const z of [bounds.min.z, bounds.max.z]) {
                  const v = new THREE.Vector3(x, y, z).project(camera);
                  points.push({ x: (v.x + 1) * window.innerWidth / 2,
                    y: (1 - v.y) * window.innerHeight / 2, z: v.z });
                }
            if (!points.every((v) => Number.isFinite(v.x) && Number.isFinite(v.y))) return null;
            return { x: Math.min(...points.map((v) => v.x)),
              y: Math.min(...points.map((v) => v.y)),
              right: Math.max(...points.map((v) => v.x)),
              bottom: Math.max(...points.map((v) => v.y)) };
          } catch (e) { return null; }
        };
        const item = (name, el, parent) => {
          const comp = el && el.components ? el.components['vr-button'] : null;
          const textEl = comp && comp.buttonText;
          const data = comp ? comp.data : null;
          return {
            name, text: data && typeof data.text === 'string' ? data.text : null,
            visible: visible(el),
            disabled: !!(data && data.disabled),
            interactive: !!(el && el.classList && el.classList.contains('clickable')
              && !(data && data.disabled) && visible(el)),
            position: position(el), rect: rect(el), textRect: rect(textEl),
            worldBounds: worldBounds(el), projectedBounds: projectedBounds(el),
            textWorldBounds: worldBounds(textEl),
            textProjectedBounds: projectedBounds(textEl),
            style: style(el), textStyle: style(textEl),
            parent: parent || null,
          };
        };
        const controls = [
          ['tab-control', p.tabControlButton, 'tabs'],
          ['tab-general', p.tabGeneralButton, 'tabs'],
          ['tab-recording', p.tabRecordingButton, 'tabs'],
          ['tab-testing', p.tabTestingButton, 'tabs'],
          ['trigger', p.triggerModeButton, 'controls'],
          ['natural-arc', p.naturalWristArcButton, 'controls'],
          ['control-scheme', p.controlSchemeButton, 'controls'],
          ['mapping-nav', p.mappingNavButton, 'controls'],
          ['movement-clamps', p.movementClampsButton, 'controls'],
          ['joint-custom', p.jointCustomButton, 'controls'],
          ['ee-custom', p.endEffectorCustomButton, 'controls'],
          ['clamp-help-1', p.customHelpLine1, 'controls'],
          ['clamp-help-2', p.customHelpLine2, 'controls'],
          ['clamp-help-3', p.customHelpLine3, 'controls'],
          ['precision-status', p.precisionStatusText, 'controls'],
          ['mapping-apply', p.mappingApplyButton, 'mapping'],
          ['mapping-back', p.mappingBackButton, 'mapping'],
          ['trace-start', p.d1bStartButton, 'testing'],
          ['trace-stop', p.d1bStopButton, 'testing'],
          ['trace-save', p.d1bSavePcButton, 'testing'],
          ['trace-download', p.d1bDownloadButton, 'testing'],
          ['capture-start', p.testingCaptureStartButton, 'testing'],
          ['capture-stop', p.testingCaptureStopButton, 'testing'],
        ];
        const elements = controls.map(([name, el, parent]) => item(name, el, parent));
        for (const input of (p.mappingInputOrder || [])) {
          const el = p.mappingButtonByInput && p.mappingButtonByInput[input];
          elements.push(item('mapping-' + input, el, 'mapping-row'));
        }
        const visibleButtons = elements.filter((x) => x.visible && x.text !== null);
        const duplicateLabels = [];
        const seen = new Map();
        for (const x of visibleButtons) {
          const list = seen.get(x.text) || [];
          list.push(x.name); seen.set(x.text, list);
        }
        for (const [text, names] of seen) if (names.length > 1) duplicateLabels.push({ text, names });
        const warnings = [];
        const navCount = visibleButtons.filter((x) => x.text === 'Custom Controller Mapping  >').length;
        // The mapping nav row lives on the Control tab, so the uniqueness
        // expectation only applies there: other tabs (including the Testing
        // tab, a normal peer tab) legitimately show zero.
        if (!p.mappingOpen
          && (p.activeTab || null) === 'control' && navCount !== 1) {
          warnings.push('expected one Custom Controller Mapping nav, found ' + navCount);
        }
        const teleopHits = visibleButtons.filter((x) => typeof x.text === 'string'
          && x.text.indexOf('Teleoperation') !== -1);
        if (teleopHits.length) warnings.push('stale Teleoperation title: '
          + teleopHits.map((x) => x.name).join(', '));
        if (duplicateLabels.length) warnings.push('duplicate visible button labels');
        // 6-row model: the overlap check covers the binding rows
        // (parent 'mapping-row') together with Apply/Back (parent
        // 'mapping'), so the dynamic notice/status/Apply/Back seats cannot
        // silently collide with the rows. No mapping-clutch element or
        // Clutch Input: selector text may exist anywhere.
        const staleClutch = elements.filter((x) => x.name === 'mapping-clutch'
          || (x.visible && typeof x.text === 'string'
            && x.text.indexOf('Clutch Input:') !== -1));
        if (staleClutch.length) warnings.push('stale clutch selector content: '
          + staleClutch.map((x) => x.name).join(', '));
        const yRows = visibleButtons.filter((x) => x.position
            && (x.parent === 'mapping' || x.parent === 'mapping-row'))
          .map((x) => ({ name: x.name, y: x.position.y, height: 0.075 }));
        for (let i = 0; i < yRows.length; i++) for (let j = i + 1; j < yRows.length; j++) {
          if (Math.abs(yRows[i].y - yRows[j].y) < Math.max(yRows[i].height, yRows[j].height) - 0.005) {
            warnings.push('mapping rows overlap: ' + yRows[i].name + '/' + yRows[j].name);
          }
        }
        // The retired wrist-compensation row must be absent page-side: scan
        // every live button label for the retired 'Wrist ... Compensation'
        // wording (matched as two halves so the retired token never
        // re-enters the harness) and warn if it resurfaces.
        const retiredRows = Array.from(document.querySelectorAll('[vr-button]'))
          .map((el) => el && el.components && el.components['vr-button'])
          .filter((c) => c && c.data && typeof c.data.text === 'string'
            && c.data.text.indexOf('Wrist') !== -1
            && c.data.text.indexOf('Compensation') !== -1)
          .map((c) => c.data.text);
        if (retiredRows.length) warnings.push('retired wrist compensation row present: '
          + retiredRows.join(' | '));
        const trigger = elements.find((x) => x.name === 'trigger');
        if (String(p.controlScheme || '').toLowerCase() === 'alternative'
          && trigger && (!trigger.visible || !trigger.disabled)) {
          warnings.push('Alternative Trigger row is not visible and disabled');
        }
        const apply = elements.find((x) => x.name === 'mapping-apply');
        const back = elements.find((x) => x.name === 'mapping-back');
        if (apply && back && apply.position && back.position && apply.position.y <= back.position.y) {
          warnings.push('Apply/Back order is not top-to-bottom');
        }
        const panelBounds = worldBounds(p.panel);
        if (panelBounds) {
          for (const child of visibleButtons) {
            const bounds = worldBounds((controls.find(([name]) => name === child.name) || [])[1]
              || (p.mappingButtonByInput && p.mappingButtonByInput[child.name.replace('mapping-', '')]));
            if (!bounds || !['controls', 'mapping', 'mapping-row'].includes(child.parent)) continue;
            const margin = 0.05;
            if (bounds.min.x < panelBounds.min.x - margin || bounds.max.x > panelBounds.max.x + margin
              || bounds.min.y < panelBounds.min.y - margin || bounds.max.y > panelBounds.max.y + margin) {
              warnings.push('visible content outside panel bounds: ' + child.name);
            }
          }
        }
        const panelProjected = projectedBounds(p.panel);
        if (panelProjected) {
          const outside = (inner, outer, margin = 2) => inner && (
            inner.x < outer.x - margin || inner.y < outer.y - margin
            || inner.right > outer.right + margin || inner.bottom > outer.bottom + margin);
          for (const child of visibleButtons) {
            if (!['controls', 'mapping', 'mapping-row'].includes(child.parent)) continue;
            if (outside(child.textProjectedBounds, panelProjected)) {
              warnings.push('visible text outside projected panel bounds: ' + child.name);
            }
          }
        }
        const viewportViolations = [];
        const viewport = { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight };
        const outsideViewport = (bounds, margin = 2) => bounds && (
          bounds.x < viewport.left - margin || bounds.y < viewport.top - margin
          || bounds.right > viewport.right + margin || bounds.bottom > viewport.bottom + margin);
        for (const child of visibleButtons) {
          if (!['tabs', 'controls', 'mapping', 'mapping-row'].includes(child.parent)) continue;
          if (outsideViewport(child.textProjectedBounds)) viewportViolations.push(child.name + ':text');
          else if (outsideViewport(child.projectedBounds)) viewportViolations.push(child.name + ':button');
        }
        if (viewportViolations.length) warnings.push(
          'visible content outside screenshot viewport: ' + viewportViolations.join(', '));
        return {
          activeTab: p.activeTab || null, scheme: p.controlScheme || null,
          mappingOpen: !!p.mappingOpen, naturalArc: p.naturalWristArc || null,
          retiredRows,
          viewport: { width: window.innerWidth, height: window.innerHeight,
            devicePixelRatio: window.devicePixelRatio },
          elements, duplicateLabels, warnings, viewportViolations,
          panel: { rect: rect(p.panel), position: position(p.panel), style: style(p.panel) },
        };
      } catch (e) { return { error: String(e && e.message), warnings: ['visual audit threw'] }; }
    },
    // Reframe only the synthetic headless camera around the active production
    // panel. This is test capture framing, not a production UI/layout change.
    frameVisual() {
      try {
        const scene = document.querySelector('a-scene');
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        const camera = scene && scene.camera;
        if (!scene || !p || !p.panel || !camera || !window.THREE) return { ok: false };
        const visible = (el) => {
          try {
            let cur = el;
            while (cur) {
              if (cur.getAttribute && cur.getAttribute('visible') === false) return false;
              cur = cur.parentElement;
            }
            return true;
          } catch (e) { return false; }
        };
        // Bound only the active websocket-panel subtree. The scene also has
        // camera/video scenery (including its "No cameras available" plane);
        // that world content must never make the B7 panel smaller in a
        // capture. Keep the explicit controls list so hidden inactive rows do
        // not enlarge the frame, while requiring every target to be a real
        // descendant of the production teleoperation panel.
        const entities = [
          p.panel, p.tabControlButton, p.tabGeneralButton, p.tabRecordingButton,
          p.tabTestingButton,
          p.triggerModeButton,
          p.naturalWristArcButton,           p.controlSchemeButton, p.mappingNavButton,
          p.mappingApplyButton, p.mappingBackButton,
          ...((p.mappingInputOrder || []).map((input) =>
            p.mappingButtonByInput && p.mappingButtonByInput[input])),
        ].filter((el) => el && el.object3D && visible(el)
          && (el === p.panel || p.panel.contains(el)));
        const contentBox = () => {
          const box = new THREE.Box3();
          for (const el of entities) {
            const child = new THREE.Box3().setFromObject(el.object3D);
            if (!child.isEmpty()) box.union(child);
          }
          return box;
        };
        // Freeze the production follow-headset component before sampling the
        // root pose so the normal, bounds, and screenshot use one orientation.
        // The pre-framing value is stashed once (nested frame calls during a
        // settle/re-frame must not overwrite it with false) and restored
        // by restoreVisualLook() after the capture, so later scenario steps
        // behave normally. Test capture framing only, never production UI.
        const look = p.panel.components && p.panel.components['look-at-headset'];
        let lookPrev = null;
        try {
          if (look) {
            lookPrev = (look.data && typeof look.data.enabled === 'boolean')
              ? look.data.enabled : true;
            if (typeof window.__teleopVisualLookPrev !== 'boolean') {
              window.__teleopVisualLookPrev = lookPrev;
            }
            look.data.enabled = false;
          }
        } catch (e) {}
        // Pose the camera ENTITY in world space, not scene.camera local
        // space. scene.camera is parented under a camera entity (the
        // default head pose around y=1.6); writing camera.position only
        // shifts it relative to that parent, so the render viewpoint stays
        // high/oblique while the local projection math looks centered.
        // Moving the entity holder puts the real render camera on the
        // panel front normal. Stash the entity local pose once per
        // sequence; restoreVisualLook() puts it back afterwards. The
        // entity rig controls (look-controls/wasd-controls on the
        // injected default camera) are suspended too: their ticks
        // otherwise overwrite the framed entity orientation before the
        // screenshot, leaving the position we set but the default
        // facing (verified against the rendered PNG evidence).
        const camEl = scene.querySelector('[camera]');
        try {
          if (camEl && camEl.object3D && !window.__teleopVisualCamPrev) {
            window.__teleopVisualCamPrev = {
              position: [camEl.object3D.position.x,
                camEl.object3D.position.y, camEl.object3D.position.z],
              quaternion: [camEl.object3D.quaternion.x,
                camEl.object3D.quaternion.y, camEl.object3D.quaternion.z,
                camEl.object3D.quaternion.w],
            };
          }
        } catch (e) {}
        try {
          const rig = camEl && camEl.components ? camEl.components : null;
          const rigPrev = window.__teleopVisualRigPrev || {};
          for (const key of ['look-controls', 'wasd-controls']) {
            const comp = rig ? rig[key] : null;
            if (comp && comp.data && typeof comp.data.enabled === 'boolean') {
              if (typeof rigPrev[key] !== 'boolean') rigPrev[key] = comp.data.enabled;
              comp.data.enabled = false;
            }
          }
          window.__teleopVisualRigPrev = rigPrev;
        } catch (e) {}
        scene.object3D.updateMatrixWorld(true);
        const initialBox = contentBox();
        // Empty bounds: nothing to frame. look-at-headset and the rig are
        // already suspended above, so restore inline before returning; the
        // next frameVisual() call re-stashes from the live pose.
        if (initialBox.isEmpty()) {
          try { api.restoreVisualLook(); } catch (e) {}
          return { ok: false, error: 'visual content bounds empty' };
        }
        const center = initialBox.getCenter(new THREE.Vector3());
        const size = initialBox.getSize(new THREE.Vector3());
        // Keep the production panel pose, but place the synthetic camera on
        // the panel's actual world-space front normal. Approaching along a
        // fixed scene-Z axis makes a yawed panel look like a narrow trapezoid.
        const panelQuaternion = new THREE.Quaternion();
        p.panel.object3D.getWorldQuaternion(panelQuaternion);
        const front = new THREE.Vector3(0, 0, 1).applyQuaternion(panelQuaternion).normalize();
        const up = new THREE.Vector3(0, 1, 0).applyQuaternion(panelQuaternion).normalize();
        const aspect = Math.max(0.5, window.innerWidth / Math.max(1, window.innerHeight));
        // Stash the render-camera props frameVisual mutates (up/aspect)
        // once per sequence; restoreVisualLook() puts them back so later
        // scenario steps render from the normal simulated viewpoint.
        try {
          if (!window.__teleopVisualCamPropsPrev && camera && camera.up) {
            window.__teleopVisualCamPropsPrev = {
              up: [camera.up.x, camera.up.y, camera.up.z],
              aspect: camera.aspect,
            };
          }
        } catch (e) {}
        if (typeof camera.aspect === 'number') camera.aspect = aspect;
        const safeMargin = 28;
        const availableWidth = Math.max(1, window.innerWidth - safeMargin * 2);
        const availableHeight = Math.max(1, window.innerHeight - safeMargin * 2);
        // Start close enough for the active UI to occupy most of the frame;
        // the loops below back off only when width/height would cross the
        // viewport safety margin (mapping screens are taller), then move
        // back in while occupancy is low so text stays readable.
        let distance = Math.max(0.22, size.y * 0.16, (size.x / aspect) * 0.16);
        const _desiredPos = new THREE.Vector3();
        const _desiredMat = new THREE.Matrix4();
        const _desiredQuat = new THREE.Quaternion();
        const _inv = new THREE.Matrix4();
        const _world = new THREE.Matrix4();
        const _unit = new THREE.Vector3(1, 1, 1);
        const _parentInv = new THREE.Matrix4();
        const _local = new THREE.Matrix4();
        const _localPos = new THREE.Vector3();
        const _localQuat = new THREE.Quaternion();
        const _localScale = new THREE.Vector3();
        const apply = () => {
          // Desired camera WORLD pose: on the panel front normal, up from
          // the panel quaternion, facing the content center.
          _desiredPos.copy(center).addScaledVector(front, distance);
          _desiredMat.lookAt(_desiredPos, center, up);
          _desiredQuat.setFromRotationMatrix(_desiredMat);
          if (camEl && camEl.object3D && camEl.object3D.parent) {
            // Camera world = entity world * camera local, so the entity
            // world target is the desired world pose times the inverse of
            // the camera local matrix (identity for the default camera,
            // handled exactly here either way).
            camera.updateMatrixWorld(true);
            _inv.copy(camera.matrix).invert();
            _world.compose(_desiredPos, _desiredQuat, _unit);
            _world.multiply(_inv);
            _parentInv.copy(camEl.object3D.parent.matrixWorld).invert();
            _local.multiplyMatrices(_parentInv, _world);
            _local.decompose(_localPos, _localQuat, _localScale);
            camEl.object3D.position.copy(_localPos);
            camEl.object3D.quaternion.copy(_localQuat);
          } else {
            camera.position.copy(_desiredPos);
            camera.up.copy(up);
            camera.lookAt(center);
          }
          camera.up.copy(up);
          scene.object3D.updateMatrixWorld(true);
          camera.updateMatrixWorld(true);
          camera.updateProjectionMatrix();
        };
        const project = () => {
          const bounds = contentBox();
          if (bounds.isEmpty()) return null;
          const points = [];
          for (const x of [bounds.min.x, bounds.max.x])
            for (const y of [bounds.min.y, bounds.max.y])
              for (const z of [bounds.min.z, bounds.max.z]) {
                const v = new THREE.Vector3(x, y, z).project(camera);
                points.push({ x: (v.x + 1) * window.innerWidth / 2,
                  y: (1 - v.y) * window.innerHeight / 2 });
              }
          if (!points.every((v) => Number.isFinite(v.x) && Number.isFinite(v.y))) return null;
          return { x: Math.min(...points.map((v) => v.x)),
            y: Math.min(...points.map((v) => v.y)),
            right: Math.max(...points.map((v) => v.x)),
            bottom: Math.max(...points.map((v) => v.y)) };
        };
        let projected = null;
        for (let i = 0; i < 5; i++) {
          apply();
          projected = project();
          if (!projected) break;
          const scale = Math.max(1,
            (projected.right - projected.x) / availableWidth,
            (projected.bottom - projected.y) / availableHeight);
          if (scale <= 1.01) break;
          distance *= scale * 1.03;
        }
        apply();
        projected = project();
        // Zoom back in while the panel occupies too little of the viewport
        // (small text is unreadable to the visual analyst). Every step is
        // validated against the safety margin, so a deeper panel can never
        // push a protruding corner out of frame: overshoot restores the
        // last fitting pose. The 0.40 target stops pushing once the view
        // is a filled close-up; tall panels are fit-limited below it and
        // keep their largest fitting pose.
        for (let i = 0; i < 6; i++) {
          if (!projected) break;
          const area = (projected.right - projected.x) * (projected.bottom - projected.y);
          const occupancy = area / (window.innerWidth * window.innerHeight);
          if (occupancy >= 0.4) break;
          const tighter = distance / 1.12;
          if (tighter < 0.12) break;
          distance = tighter;
          apply();
          const next = project();
          if (!next) { distance *= 1.12; apply(); projected = project(); break; }
          // Placement uses the same safeMargin the cornersInside invariant
          // demands (1px tolerance for float noise), so a future
          // off-center change cannot pass trial-fit yet fail
          // framing-corners by construction.
          const fits = (next.right - next.x) <= availableWidth
            && (next.bottom - next.y) <= availableHeight
            && next.x >= safeMargin - 1 && next.y >= safeMargin - 1
            && next.right <= window.innerWidth - safeMargin + 1
            && next.bottom <= window.innerHeight - safeMargin + 1;
          if (!fits) {
            distance *= 1.12;
            apply();
            projected = project();
            break;
          }
          projected = next;
        }
        // Rich framing numbers for the objective suite invariants (no pixel
        // diffs): pose, facing, centering, occupancy, row readability,
        // corner margin. All in CSS px at the live viewport.
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        const camWorld = new THREE.Vector3();
        try { camera.getWorldPosition(camWorld); }
        catch (e) { camWorld.copy(camera.position); }
        const toCamera = camWorld.clone().sub(center).normalize();
        const facingDot = front.dot(toCamera);
        const centerPx = center.clone().project(camera);
        const centerPxX = (centerPx.x + 1) * vw / 2;
        const centerPxY = (1 - centerPx.y) * vh / 2;
        const offsetPx = Math.hypot(centerPxX - vw / 2, centerPxY - vh / 2);
        const offsetDiag = offsetPx / Math.hypot(vw, vh);
        const projW = projected ? projected.right - projected.x : 0;
        const projH = projected ? projected.bottom - projected.y : 0;
        const occupancyPct = (projW * projH) / (vw * vh) * 100;
        const cornerMarginPx = projected
          ? Math.min(projected.x, projected.y, vw - projected.right, vh - projected.bottom)
          : null;
        const cornersInside = projected
          ? projected.x >= safeMargin && projected.y >= safeMargin
            && projected.right <= vw - safeMargin && projected.bottom <= vh - safeMargin
          : false;
        let minRowHeightPx = null;
        try {
          for (const el of entities) {
            const child = new THREE.Box3().setFromObject(el.object3D);
            if (child.isEmpty()) continue;
            let lo = Infinity, hi = -Infinity;
            for (const x of [child.min.x, child.max.x])
              for (const y of [child.min.y, child.max.y])
                for (const z of [child.min.z, child.max.z]) {
                  const v = new THREE.Vector3(x, y, z).project(camera);
                  if (!Number.isFinite(v.y)) { lo = Infinity; break; }
                  const py = (1 - v.y) * vh / 2;
                  if (py < lo) lo = py;
                  if (py > hi) hi = py;
                }
            if (Number.isFinite(lo) && Number.isFinite(hi) && hi > lo
              && (minRowHeightPx === null || hi - lo < minRowHeightPx)) {
              minRowHeightPx = hi - lo;
            }
          }
        } catch (e) { minRowHeightPx = null; }
        // Rig diagnostics: which entity the render camera lives under and
        // its world pose at apply time (the render camera must match the
        // framed pose; any tick that rewrites it shows up as drift).
        let rigInfo = { count: -1, tag: null, components: [],
          entityWorld: null, cameraUnderEntity: false };
        try {
          const list = scene.querySelectorAll('[camera]');
          rigInfo.count = list ? list.length : -1;
          rigInfo.tag = camEl ? camEl.tagName : null;
          const comps = camEl && camEl.components ? camEl.components : {};
          rigInfo.components = Object.keys(comps).sort();
          if (camEl && camEl.object3D) {
            const ewp = new THREE.Vector3();
            const ewq = new THREE.Quaternion();
            camEl.object3D.getWorldPosition(ewp);
            camEl.object3D.getWorldQuaternion(ewq);
            rigInfo.entityWorld = { position: [ewp.x, ewp.y, ewp.z],
              quaternion: [ewq.x, ewq.y, ewq.z, ewq.w] };
            rigInfo.cameraUnderEntity = camera === camEl.object3D
              || (camEl.object3D.children
                && camEl.object3D.children.indexOf(camera) !== -1);
          }
        } catch (e) { rigInfo.error = String(e && e.message); }
        return { ok: true, mode: 'inspection', fallback: null,
          camera: { x: camWorld.x, y: camWorld.y,
            z: camWorld.z },
          cameraEntityFound: !!(camEl && camEl.object3D),
          rig: rigInfo,
          cameraQuaternion: { x: camera.quaternion.x, y: camera.quaternion.y,
            z: camera.quaternion.z, w: camera.quaternion.w },
          cameraUp: { x: camera.up.x, y: camera.up.y, z: camera.up.z },
          fov: camera.fov, aspect: camera.aspect,
          center: { x: center.x, y: center.y, z: center.z },
          distance, size: { x: size.x, y: size.y, z: size.z }, projected,
          frontNormal: { x: front.x, y: front.y, z: front.z },
          panelUp: { x: up.x, y: up.y, z: up.z },
          facingDot, centerPx: { x: centerPxX, y: centerPxY },
          centerOffsetPx: offsetPx, centerOffsetDiag: offsetDiag,
          occupancyPct, minRowHeightPx, cornerMarginPx, cornersInside,
          lookSuspended: true,
          lookPrevEnabled: (typeof window.__teleopVisualLookPrev === 'boolean')
            ? window.__teleopVisualLookPrev : lookPrev,
          viewport: { width: vw, height: vh,
            devicePixelRatio: window.devicePixelRatio }, safeMargin };
      } catch (e) { return { ok: false, error: String(e && e.message) }; }
    },
    // Restore the production follow-headset component after a framing +
    // capture sequence (frameVisual stashes the pre-framing value on
    // window.__teleopVisualLookPrev). Always called from a finally block so a
    // failed screenshot cannot leave the panel frozen for later steps.
    // Also restores the camera entity pose stashed by frameVisual, so
    // later scenario steps run from the normal simulated viewpoint.
    restoreVisualLook() {
      try {
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        const look = p && p.panel && p.panel.components
          ? p.panel.components['look-at-headset'] : null;
        const prev = (typeof window.__teleopVisualLookPrev === 'boolean')
          ? window.__teleopVisualLookPrev : true;
        if (look) look.data.enabled = prev;
        try { delete window.__teleopVisualLookPrev; } catch (e) {}
        let cameraRestored = false;
        try {
          const stash = window.__teleopVisualCamPrev;
          const scene = document.querySelector('a-scene');
          const camEl = scene ? scene.querySelector('[camera]') : null;
          if (stash && camEl && camEl.object3D) {
            camEl.object3D.position.set(stash.position[0], stash.position[1],
              stash.position[2]);
            camEl.object3D.quaternion.set(stash.quaternion[0],
              stash.quaternion[1], stash.quaternion[2], stash.quaternion[3]);
            cameraRestored = true;
          }
          delete window.__teleopVisualCamPrev;
        } catch (e) {}
        let rigRestored = {};
        try {
          const rigPrev = window.__teleopVisualRigPrev || {};
          const scene = document.querySelector('a-scene');
          const camEl = scene ? scene.querySelector('[camera]') : null;
          const rig = camEl && camEl.components ? camEl.components : null;
          for (const key of ['look-controls', 'wasd-controls']) {
            if (typeof rigPrev[key] === 'boolean' && rig && rig[key]
              && rig[key].data && typeof rig[key].data.enabled === 'boolean') {
              rig[key].data.enabled = rigPrev[key];
              rigRestored[key] = rigPrev[key];
            }
          }
          delete window.__teleopVisualRigPrev;
        } catch (e) {}
        let camPropsRestored = false;
        try {
          const props = window.__teleopVisualCamPropsPrev;
          const scene = document.querySelector('a-scene');
          const camera = scene ? scene.camera : null;
          if (props && camera && camera.up) {
            camera.up.set(props.up[0], props.up[1], props.up[2]);
            if (typeof props.aspect === 'number') camera.aspect = props.aspect;
            camPropsRestored = true;
          }
          delete window.__teleopVisualCamPropsPrev;
        } catch (e) {}
        try {
          const scene = document.querySelector('a-scene');
          if (scene) {
            scene.object3D.updateMatrixWorld(true);
            if (scene.camera) {
              scene.camera.updateMatrixWorld(true);
              scene.camera.updateProjectionMatrix();
            }
          }
        } catch (e) {}
        return { ok: true, restoredEnabled: prev, cameraRestored, rigRestored,
          camPropsRestored };
      } catch (e) { return { ok: false, error: String(e && e.message) }; }
    },
    // Read-only camera rig pose probe (harness diagnostics): entity world
    // pose, render-camera world pose, and which rig components are present,
    // so the manifest proves which camera rendered each capture.
    visualCameraPose() {
      try {
        const scene = document.querySelector('a-scene');
        const list = scene ? scene.querySelectorAll('[camera]') : [];
        const camEl = scene ? scene.querySelector('[camera]') : null;
        const camera = scene ? scene.camera : null;
        const poseOf = (obj) => {
          if (!obj) return null;
          const wp = new THREE.Vector3();
          const wq = new THREE.Quaternion();
          try {
            obj.getWorldPosition(wp);
            obj.getWorldQuaternion(wq);
          } catch (e) { return null; }
          return { position: [wp.x, wp.y, wp.z],
            quaternion: [wq.x, wq.y, wq.z, wq.w] };
        };
        let rig = {};
        try {
          const comps = camEl && camEl.components ? camEl.components : {};
          for (const key of ['camera', 'look-controls', 'wasd-controls']) {
            if (comps[key]) {
              rig[key] = (comps[key].data && typeof comps[key].data.enabled === 'boolean')
                ? comps[key].data.enabled : true;
            }
          }
        } catch (e) {}
        return { ok: true, count: list ? list.length : -1,
          tag: camEl ? camEl.tagName : null,
          entity: poseOf(camEl ? camEl.object3D : null),
          camera: poseOf(camera), rig,
          cameraUnderEntity: !!(camEl && camera
            && (camera === camEl.object3D
              || (camEl.object3D.children
                && camEl.object3D.children.indexOf(camera) !== -1))) };
      } catch (e) { return { ok: false, error: String(e && e.message) }; }
    },
    // gripProbe: diagnostic snapshot exposure (window.__telerobotGripProbe,
    // logged per change as [telerobot][grip-probe]). Read-only; null when the
    // probe is absent (older builds).
    gripProbe() {
      try {
        const probe = window.__telerobotGripProbe || null;
        const out = { present: !!probe };
        for (const hand of ['right', 'left']) {
          try {
            out[hand] = (probe && typeof probe[hand] === 'function') ? probe[hand]() : null;
          } catch (e) { out[hand] = { error: String(e && e.message) }; }
        }
        return out;
      } catch (e) { return { present: false, error: String(e && e.message) }; }
    },
    visibility: setVisibility,
    collectConsoleErrors() { return pageErrors.slice(); },
    ackCount() { return acks.length; },
    stateCount() { return states.length; },
    // Connection-status observer log (harness instrumentation only): wraps
    // the panel's onConnectionChange post-load and records every manager
    // status emission with the editor/draft state at that moment. Lets a
    // mid-build draft discard (editor open + draft nulled) be attributed
    // to its emitter instead of surfacing as frozen row labels.
    connLog() {
      try { return (window.__teleopConnLog || []).slice(-30); }
      catch (e) { return [{ error: String(e && e.message) }]; }
    },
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

  async captureScreenshot(filePath, options = {}) {
    const params = {
      format: 'png', fromSurface: true, captureBeyondViewport: false,
    };
    if (options.clip) params.clip = options.clip;
    const shot = await this.send('Page.captureScreenshot', params);
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    const bytes = Buffer.from(shot.data, 'base64');
    fs.writeFileSync(filePath, bytes);
    // PNG IHDR stores the exact output pixel dimensions. Keep this evidence
    // alongside the requested CDP clip so review can detect a bad crop.
    const width = bytes.length >= 24 ? bytes.readUInt32BE(16) : null;
    const height = bytes.length >= 24 ? bytes.readUInt32BE(20) : null;
    return { width, height, bytes: bytes.length };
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
function visualCaptureSpec(framing, opts) {
  const viewportWidth = Number(framing?.viewport?.width) || Number(opts.viewportWidth) || 1280;
  const viewportHeight = Number(framing?.viewport?.height) || Number(opts.viewportHeight) || 900;
  const projected = framing?.projected;
  const valid = projected && [projected.x, projected.y, projected.right, projected.bottom]
    .every((value) => Number.isFinite(Number(value)))
    && projected.right > projected.x && projected.bottom > projected.y;
  if (!valid) {
    const clip = { x: 0, y: 0, width: viewportWidth, height: viewportHeight, scale: 1 };
    return { clip, padding: 0, fallback: 'full-viewport', viewportWidth, viewportHeight };
  }
  const padding = 28;
  const left = Math.max(0, Math.floor(Number(projected.x) - padding));
  const top = Math.max(0, Math.floor(Number(projected.y) - padding));
  const right = Math.min(viewportWidth, Math.ceil(Number(projected.right) + padding));
  const bottom = Math.min(viewportHeight, Math.ceil(Number(projected.bottom) + padding));
  const clip = {
    x: left, y: top, width: Math.max(1, right - left), height: Math.max(1, bottom - top), scale: 2,
  };
  return { clip, padding, fallback: null, viewportWidth, viewportHeight };
}

// Shared inspection-capture sequence: frame -> 2x rAF settle -> re-frame /
// re-project -> clip from the FRESH projection -> pixels -> post-capture
// drift probe. Used by BOTH captureVisual() and captureFailureVisual() so
// the ordering can never diverge: suspension lasts from the first frame
// through the screenshot, and each CALLER runs restoreVisualLook() in its
// own `finally` strictly after this helper returns. Never restore here.
async function runInspectionCapture(cdp, opts, filePath) {
  await cdp.evaluate('window.__teleop?.frameVisual ? window.__teleop.frameVisual() : null');
  // Let A-Frame apply visibility/material/geometry updates before sampling
  // metadata and pixels; two frames avoids a transient pending layout.
  await cdp.evaluate('new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))', true);
  const framing = await cdp.evaluate('window.__teleop?.frameVisual ? window.__teleop.frameVisual() : null');
  const audit = await cdp.evaluate('window.__teleop?.visualAudit ? window.__teleop.visualAudit() : null');
  const state = await cdp.evaluate('window.__teleop?.readState ? window.__teleop.readState() : null');
  const captureSpec = visualCaptureSpec(framing, opts);
  const screenshot = await cdp.captureScreenshot(filePath, { clip: captureSpec.clip });
  const capture = { ...captureSpec, outputWidth: screenshot.width,
    outputHeight: screenshot.height, outputBytes: screenshot.bytes };
  // Post-capture drift probe: the entity world pose sampled after the
  // screenshot vs the framed pose. Any A-Frame tick that rewrites the
  // rig between framing and pixels shows up here (diagnostic only).
  let postCapture = null;
  try {
    const post = await cdp.evaluate('window.__teleop?.visualCameraPose ? window.__teleop.visualCameraPose() : null');
    const before = framing && framing.rig && framing.rig.entityWorld;
    if (post && post.ok && before && post.entity) {
      const dx = post.entity.position[0] - before.position[0];
      const dy = post.entity.position[1] - before.position[1];
      const dz = post.entity.position[2] - before.position[2];
      const dot = Math.min(1, Math.abs(
        post.entity.quaternion[0] * before.quaternion[0]
        + post.entity.quaternion[1] * before.quaternion[1]
        + post.entity.quaternion[2] * before.quaternion[2]
        + post.entity.quaternion[3] * before.quaternion[3]));
      postCapture = { posDeltaM: Math.hypot(dx, dy, dz),
        quatAngleDeg: 2 * Math.acos(dot) * 180 / Math.PI,
        entityPost: post.entity, rigPost: post.rig || {} };
    } else {
      postCapture = { pose: post || null };
    }
  } catch (e) { postCapture = { error: String(e && e.message) }; }
  return { framing, audit, state, capture, postCapture };
}

function makeHelpers(cdp, opts, shared) {
  const ev = (expr, awaitPromise = false) => cdp.evaluate(expr, awaitPromise);
  const call = (expr) => ev(`window.__teleop.${expr}`);

  // Capture modes: 'inspection' (default) frames straight-on to the panel
  // for visual review; 'context' skips framing and keeps the original
  // simulated viewpoint for optional spatial context.
  async function captureVisual(name, metadata = {}, options = {}) {
    if (!opts.visualDir) return null;
    const mode = options.mode
      || (metadata && metadata.view)
      || 'inspection';
    const view = mode === 'context' ? 'context' : 'inspection';
    const base = String(name || 'visual').replace(/[^a-zA-Z0-9_.-]+/g, '-');
    let fileName = `${base}.png`;
    let suffix = 2;
    while (fs.existsSync(path.join(opts.visualDir, fileName))) {
      fileName = `${base}-${suffix++}.png`;
    }
    const filePath = path.join(opts.visualDir, fileName);
    if (view === 'context') {
      const audit = await call('visualAudit()');
      const state = await readState();
      const clip = { x: 0, y: 0, width: opts.viewportWidth,
        height: opts.viewportHeight, scale: 1 };
      const screenshot = await cdp.captureScreenshot(filePath, { clip });
      const capture = { clip, padding: 0, fallback: null,
        viewportWidth: opts.viewportWidth, viewportHeight: opts.viewportHeight,
        outputWidth: screenshot.width, outputHeight: screenshot.height,
        outputBytes: screenshot.bytes };
      const entry = {
        scenario: shared.scenario || opts.scenario,
        name: String(name), screenshot: fileName, view,
        capturedAt: new Date().toISOString(),
        viewport: { width: opts.viewportWidth, height: opts.viewportHeight,
          deviceScaleFactor: 1 },
        state: {
          activeTab: state?.panel?.activeTab || null,
          scheme: state?.panel?.scheme || null,
          mappingOpen: !!state?.panel?.mappingOpen,
          naturalArc: state?.runtime?.natural_wrist_arc || audit?.naturalArc || null,
          draft: state?.panel?.draft || null,
          bindings: state?.panel?.bindings || null,
          status: state?.panel?.mappingStatus || null,
          notice: state?.panel?.mappingNotice || null,
        },
        metadata: metadata || {},
        framing: { ok: true, mode: 'context', view, skipped: true,
          fallback: null, capture },
        layout: audit || { error: 'visual audit unavailable', warnings: ['missing audit'] },
        layoutWarnings: (audit && audit.warnings) || [],
        recapture: false,
      };
      shared.visualEntries = shared.visualEntries || [];
      shared.visualEntries.push(entry);
      shared.visual = shared.visual || {};
      shared.visual.entries = shared.visualEntries;
      recordVisualSnapshot(name, entry);
      return entry;
    }
    // Inspection path: one shared frame -> settle -> re-frame -> capture
    // sequence (runInspectionCapture, same helper the failure path uses).
    // The clip always comes from the post-settle re-projection, never the
    // pre-settle one. Suspension lasts from framing through the screenshot
    // and is restored in `finally`, strictly after pixels are taken.
    try {
      const seq = await runInspectionCapture(cdp, opts, filePath);
      const framing = seq.framing;
      const audit = seq.audit;
      const state = seq.state;
      const capture = seq.capture;
      const postCapture = seq.postCapture;
      const framingFallback = !(framing && framing.ok) || !!capture.fallback;
      const entry = {
        scenario: shared.scenario || opts.scenario,
        name: String(name), screenshot: fileName, view,
        capturedAt: new Date().toISOString(),
        viewport: { width: opts.viewportWidth, height: opts.viewportHeight,
          deviceScaleFactor: 1 },
        state: {
          activeTab: state?.panel?.activeTab || null,
          scheme: state?.panel?.scheme || null,
          mappingOpen: !!state?.panel?.mappingOpen,
          naturalArc: state?.runtime?.natural_wrist_arc || audit?.naturalArc || null,
          draft: state?.panel?.draft || null,
          bindings: state?.panel?.bindings || null,
          status: state?.panel?.mappingStatus || null,
          notice: state?.panel?.mappingNotice || null,
        },
        metadata: { ...(metadata || {}),
          ...(framingFallback ? { framingFallback: capture.fallback || 'framing-unavailable' } : {}) },
        framing: { ...(framing || { ok: false }), view, capture,
          postCapture: postCapture || null },
        layout: audit || { error: 'visual audit unavailable', warnings: ['missing audit'] },
        layoutWarnings: (audit && audit.warnings) || [],
        recapture: false,
      };
      shared.visualEntries = shared.visualEntries || [];
      shared.visualEntries.push(entry);
      shared.visual = shared.visual || {};
      shared.visual.entries = shared.visualEntries;
      recordVisualSnapshot(name, entry);
      return entry;
    } finally {
      try { await call('restoreVisualLook()'); } catch (e) {}
    }
  }

  // Compact per-capture framing summary in snapshots (the full numbers
  // live in entries[].framing).
  function recordVisualSnapshot(name, entry) {
    try {
      const framing = entry.framing || {};
      const capture = framing.capture || {};
      shared.visualFraming = shared.visualFraming || {};
      shared.visualFraming[String(name)] = {
        view: entry.view || null,
        ok: !!framing.ok,
        fallback: capture.fallback || framing.fallback || null,
        facingDot: framing.facingDot ?? null,
        centerOffsetDiag: framing.centerOffsetDiag ?? null,
        occupancyPct: framing.occupancyPct ?? null,
        minRowHeightPx: framing.minRowHeightPx ?? null,
        cornerMarginPx: framing.cornerMarginPx ?? null,
        outputWidth: capture.outputWidth ?? null,
        outputHeight: capture.outputHeight ?? null,
      };
      shared.visual = shared.visual || {};
      shared.visual.framing = shared.visualFraming;
    } catch (e) {}
  }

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

  async function setViewport(width, height) {
    // Harness-only viewport switch for the constrained-headset visual case:
    // the same CDP Emulation seam the main() setup uses, then a fixed dwell
    // (no settle(): this visual-only scenario never connects, so the
    // controller sequence never advances) so the A-Frame layout and the next
    // frameVisual() sample the live size. The caller restores the suite
    // viewport afterwards. Never production UI.
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: Number(width), height: Number(height),
      deviceScaleFactor: 1, mobile: false,
    });
    await sleep(1500);
  }

  async function resetViewport() {
    // Restore the suite viewport after a harness-only setViewport switch
    // (same CDP Emulation seam), then a fixed dwell (no settle(): see
    // setViewport) before continuing.
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: Number(opts.viewportWidth), height: Number(opts.viewportHeight),
      deviceScaleFactor: 1, mobile: false,
    });
    await sleep(1500);
  }

  async function clickRow(label, { prefix = false, holdMs = 150 } = {}) {
    // A click must genuinely fire through the real ray/trigger path: a
    // disabled/swallowed press (ok:true, fired:false) is a loud failure,
    // never a silent pass. Every clickRow target in every scenario is an
    // always-enabled row when clicked (settles guarantee no pending state).
    const res = await ev(
      `window.__teleop.pointAndClick(${JSON.stringify(label)}, {prefix: ${prefix}, holdMs: ${holdMs}})`,
      true);
    if (!res || !res.ok || !res.fired) {
      throw new Error('pointAndClick failed: ' + JSON.stringify(res));
    }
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
    // Draft UX: row taps cycle the LOCAL draft only. Every tap must fire
    // through the real ray/trigger path (fired:true); a tap whose held
    // press is cancelled fails loudly instead of silently desyncing the
    // draft. The backend must observe ZERO applies during the whole batch:
    // ack/state counts are unchanged across the taps.
    const ack0 = await ev('window.__teleop.ackCount()');
    const st0 = await ev('window.__teleop.stateCount()');
    for (let i = 0; i < times; i++) {
      const res = await ev(
        `window.__teleop.clickMappingRow(${JSON.stringify(inputPrefix)}, 150)`, true);
      if (!res || !res.ok || !res.fired) {
        throw new Error(`mapping tap failed ${inputPrefix} #${i}: ` + JSON.stringify(res));
      }
      // Same-row re-arm cooldown (see setScheme).
      await sleep(450);
    }
    const ack1 = await ev('window.__teleop.ackCount()');
    const st1 = await ev('window.__teleop.stateCount()');
    if (ack1 !== ack0 || st1 !== st0) {
      throw new Error(`draft taps reached the backend: acks ${ack0}->${ack1} states ${st0}->${st1}`);
    }
  }

  // Row-based mapping helpers (6-row Clutch model: no clutch selector).
  // Row display labels by input id; the engage holder reads '<base> — Clutch'
  // (no colon, no action suffix), every other row '<base>: <action>'.
  const MAPPING_ROW_BASE = {
    grip: 'Grip',
    trigger: 'Trigger',
    face_primary: 'A / X',
    face_secondary: 'B / Y',
    thumbstick_y: 'Thumbstick Up / Down',
    thumbstick_x: 'Thumbstick Left / Right',
  };

  function mappingRowPrefix(input) {
    if (Object.prototype.hasOwnProperty.call(MAPPING_ROW_BASE, input)) {
      return MAPPING_ROW_BASE[input] + ':';
    }
    return input;
  }

  function mappingExpectedLabel(input, actionText) {
    const base = Object.prototype.hasOwnProperty.call(MAPPING_ROW_BASE, input)
      ? MAPPING_ROW_BASE[input]
      : String(input).replace(/:$/, '');
    if (String(actionText).toLowerCase() === 'clutch') return `${base} — Clutch`;
    return `${base}: ${actionText}`;
  }

  async function tapMappingRowToLabels(inputPrefix, expectedLabels, maxTaps = 8) {
    // Seed-independent draft build: tap until the row shows ANY of the
    // expected labels (intermediate drafts are never sent, so only the
    // final label matters). Zero backend traffic per tap is enforced by
    // tapMappingRow. Fail FAST when the editor has no open draft (closed
    // or discarded mid-build): row taps then no-op with frozen labels and
    // would spin to maxTaps with a bare label as the only evidence.
    const want = Array.isArray(expectedLabels) ? expectedLabels : [expectedLabels];
    for (let i = 0; i < maxTaps; i++) {
      const label = await ev(`window.__teleop.mappingRowLabel(${JSON.stringify(inputPrefix)})`);
      if (want.indexOf(label) !== -1) return i;
      const preTap = await readState();
      if (!preTap.panel || !preTap.panel.mappingOpen || !preTap.panel.draft) {
        throw new Error(`mapping row ${inputPrefix} has no open draft (editor closed or draft discarded mid-build): ` +
          `mappingOpen=${!!(preTap.panel && preTap.panel.mappingOpen)} ` +
          `connected=${preTap.connected} seq=${preTap.sequence} last=${label}`);
      }
      await tapMappingRow(inputPrefix, 1);
    }
    const label = await ev(`window.__teleop.mappingRowLabel(${JSON.stringify(inputPrefix)})`);
    if (want.indexOf(label) !== -1) return maxTaps;
    const postState = await readState();
    const connLog = await ev('window.__teleop.connLog()');
    throw new Error(`mapping row ${inputPrefix} never reached ${JSON.stringify(want)}: last=${label} ` +
      `draft=${JSON.stringify(((postState.panel || {}).draft || {}).bindings || null)} ` +
      `mappingOpen=${!!(postState.panel && postState.panel.mappingOpen)} ` +
      `connected=${postState.connected} connLog=${JSON.stringify(connLog)}`);
  }

  async function tapMappingRowToLabel(inputPrefix, expectedLabel, maxTaps = 8) {
    return tapMappingRowToLabels(inputPrefix, [expectedLabel], maxTaps);
  }

  async function tapMappingRowUntil(input, actionText, maxTaps = 8) {
    // Cycle the named binding row until it shows the target action (Clutch
    // included for eligible rows: grip/trigger/faces). NON-DESTRUCTIVE
    // product rule: a tap changes ONLY the tapped row, so landing on Clutch
    // while another row holds it yields a transient two-Clutch draft
    // (red block, Apply disabled) and cycling the holder away yields a
    // zero-Clutch draft (red block) — callers clear the other holder
    // explicitly (see tapRowNonDestructive / moveClutchNonDestructive).
    // Clutch accepts BOTH renders: '<base> — Clutch' as the sole holder and
    // '<base>: Clutch' while another row holds it first (the row DOES hold
    // engage either way; stopping at the colon form is correct).
    const prefix = mappingRowPrefix(input);
    const expected = mappingExpectedLabel(input, actionText);
    if (String(actionText).toLowerCase() === 'clutch') {
      const base = Object.prototype.hasOwnProperty.call(MAPPING_ROW_BASE, input)
        ? MAPPING_ROW_BASE[input] : String(input).replace(/:$/, '');
      return tapMappingRowToLabels(prefix, [expected, `${base}: Clutch`], maxTaps);
    }
    return tapMappingRowToLabels(prefix, [expected], maxTaps);
  }

  async function mappingHolderInput() {
    // Draft input currently showing the '— Clutch' holder suffix, or null.
    const rows = await ev('window.__teleop.editorRows()');
    const visible = ((rows || {}).visible || []).concat((rows || {}).rows || []);
    for (const input of Object.keys(MAPPING_ROW_BASE)) {
      const base = MAPPING_ROW_BASE[input];
      if (visible.some((t) => String(t) === `${base} — Clutch`)) return input;
    }
    return null;
  }

  async function mappingEditorInventory() {
    // 6-row editor inventory: every binding row present with its label.
    const audit = await ev('window.__teleop.editorRows()');
    const labels = ((audit || {}).visible || []);
    const rows = [];
    for (const input of Object.keys(MAPPING_ROW_BASE)) {
      const base = MAPPING_ROW_BASE[input];
      const label = labels.find((t) => String(t) === `${base} — Clutch`
        || String(t).indexOf(base + ':') === 0) || null;
      rows.push({ input, base, label });
    }
    return { open: !!(audit && audit.open), rows, labels };
  }

  async function applyMapping(expectedScheme) {
    // Explicit Apply: exactly ONE backend apply (one new ack), the pending
    // state clears, the editor closes, and the mapping is effective.
    const ack0 = await ev('window.__teleop.ackCount()');
    const res = await ev(`window.__teleop.clickMappingButton('Apply', 150)`, true);
    if (!res || !res.ok || !res.fired) {
      throw new Error('mapping Apply tap failed: ' + JSON.stringify(res));
    }
    await waitFor(async () => (await ev('window.__teleop.ackCount()')) > ack0,
      { desc: 'mapping apply ack' });
    const s = await settle();
    await sleep(450);
    if (s.panel.mappingOpen) throw new Error('Apply did not close the mapping editor');
    if (s.panel.pending) throw new Error('Apply left the pending state armed');
    if (expectedScheme && s.panel.scheme !== expectedScheme) {
      throw new Error(`Apply did not reach ${expectedScheme}: ` + JSON.stringify(s.panel));
    }
    return s;
  }

  async function backFromMapping() {
    // Back discards the draft: the editor closes and the backend observes
    // ZERO applies (ack/state counts unchanged). The sub-page back row is
    // labeled with a left arrow (same discard semantics as Back).
    const ack0 = await ev('window.__teleop.ackCount()');
    const st0 = await ev('window.__teleop.stateCount()');
    const res = await ev(`window.__teleop.clickMappingButton('← Back to Controls', 150)`, true);
    if (!res || !res.ok || !res.fired) {
      throw new Error('mapping Back tap failed: ' + JSON.stringify(res));
    }
    await sleep(450);
    const s = await readState();
    if (s.panel.mappingOpen) throw new Error('Back did not close the mapping editor');
    const ack1 = await ev('window.__teleop.ackCount()');
    const st1 = await ev('window.__teleop.stateCount()');
    if (ack1 !== ack0 || st1 !== st0) {
      throw new Error(`Back reached the backend: acks ${ack0}->${ack1} states ${st0}->${st1}`);
    }
    return s;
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

  async function clickTesting(label, group) {
    // Debug Testing/Trace buttons through the same real ray/trigger path
    // as every other row: a hidden match never resolves and a disabled
    // press is swallowed (ok:true, fired:false), so either fails loudly.
    const res = await ev(
      `window.__teleop.clickTestingButton(${JSON.stringify(label)}, ${JSON.stringify(group || null)}, 150)`,
      true);
    if (!res || !res.ok || !res.fired) {
      throw new Error('testing press failed: ' + JSON.stringify(res));
    }
    return res;
  }

  return { ev, call, waitFor, readState, settle, waitAcks, setViewport, resetViewport, clickRow, setScheme, tapMappingRow, tapMappingRowUntil, tapMappingRowToLabel, mappingHolderInput, mappingEditorInventory, mappingRowPrefix, mappingExpectedLabel, applyMapping, backFromMapping, ensureConnected, clickTesting, captureVisual };
}

function newResult(scenario, seed) {
  return {
    scenario, seed, ok: true, errors: [], snapshots: {}, phases: [],
    steps: [], counters: null, consoleErrors: [], netFailures: [],
    consoleFatal: [], netFatal: [], pageErrors: [],
    acks: [], states: [], durationMs: 0, visual: { entries: [], warnings: [] },
  };
}

function htmlEscape(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function writeVisualArtifacts(opts, result) {
  if (!opts.visualDir) return;
  fs.mkdirSync(opts.visualDir, { recursive: true });
  const entries = result.visual?.entries || [];
  for (const entry of entries) {
    if (typeof entry.view !== 'string') {
      entry.view = (entry.framing && entry.framing.view) || 'inspection';
    }
    if (typeof entry.recapture !== 'boolean') entry.recapture = false;
  }
  const manifest = {
    schema: 'telerobot.visual-manifest/v1',
    scenario: result.scenario, seed: result.seed,
    capturedAt: new Date().toISOString(),
    viewport: { width: opts.viewportWidth, height: opts.viewportHeight,
      deviceScaleFactor: 1 },
    screenshots: entries,
    // `entries` is the canonical key the suite analysis reads; kept as an
    // alias of `screenshots` for older readers.
    entries,
    // Set to true by the suite when a visual:framing:* invariant fails
    // (see browser_suite.propagate_recapture_required); the orchestrator /
    // visual analyst must honor it and recapture, not silently accept.
    recaptureRequired: false,
    framing: result.visual?.framing || {},
    warnings: entries.flatMap((e) => (e.layoutWarnings || []).map((warning) => ({
      screenshot: e.screenshot, warning,
    }))),
    headlessLimitation: 'Headless Chrome/SwiftShader is not proof of exact Quest headset appearance.',
  };
  result.visual.manifest = 'visual_manifest.json';
  result.visual.warnings = manifest.warnings;
  fs.writeFileSync(path.join(opts.visualDir, 'visual_manifest.json'),
    JSON.stringify(manifest, null, 2));
  const viewLabel = (entry) => (entry.view === 'context'
    ? 'VR Context View' : 'Inspection View');
  const ordered = [...entries].sort((a, b) =>
    (a.view === 'context' ? 1 : 0) - (b.view === 'context' ? 1 : 0));
  const cards = ordered.map((entry) => {
    const warnings = entry.layoutWarnings?.length
      ? `<p class="warn">Warnings: ${htmlEscape(entry.layoutWarnings.join('; '))}</p>` : '';
    const recapture = entry.recapture
      ? `<p class="warn">Recapture required (framing invariant failed)</p>` : '';
    return `<figure><img src="${htmlEscape(entry.screenshot)}" alt="${htmlEscape(entry.name)}">` +
      `<figcaption><strong>${htmlEscape(entry.name)}</strong> — ${htmlEscape(viewLabel(entry))}` +
      `<br>${htmlEscape(entry.state?.activeTab || '')} / ${htmlEscape(entry.state?.scheme || '')}` +
      `${warnings}${recapture}<details><summary>capture framing</summary><pre>${htmlEscape(JSON.stringify(entry.framing?.capture || {}, null, 2))}</pre></details>` +
      `<details><summary>layout metadata</summary><pre>${htmlEscape(JSON.stringify(entry.layout, null, 2))}</pre></details>` +
      `</figcaption></figure>`;
  }).join('\n');
  const html = `<!doctype html><meta charset="utf-8"><title>TeLeRobot visual inspection</title>
<style>body{font:14px system-ui;background:#202124;color:#eee;margin:20px}h1{font-size:20px}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:16px}figure{margin:0;background:#303134;padding:10px;border-radius:8px}img{display:block;width:100%;background:#111}figcaption{padding-top:8px}.warn{color:#ffd54f}pre{max-height:320px;overflow:auto;white-space:pre-wrap}</style>
<h1>TeLeRobot visual inspection — ${htmlEscape(result.scenario)}</h1>
<p>Viewport ${opts.viewportWidth}×${opts.viewportHeight}; screenshots are real production page renders. ${htmlEscape(manifest.headlessLimitation)}</p><main>${cards}</main>`;
  fs.writeFileSync(path.join(opts.visualDir, 'visual_report.html'), html);
}

async function captureFailureVisual(cdp, opts, result) {
  if (!cdp || !opts.visualDir) return;
  try {
    fs.mkdirSync(opts.visualDir, { recursive: true });
    const fileName = 'failure-current.png';
    // Failure artifacts run the SAME shared inspection sequence as
    // captureVisual (frame -> settle -> re-frame -> fresh clip -> pixels
    // -> drift) when the panel exists. Restore runs in `finally` strictly
    // after the helper returns, so failure pixels can never come from the
    // restored viewpoint while the clip describes the framed pose.
    let seq = null;
    try {
      seq = await runInspectionCapture(cdp, opts, path.join(opts.visualDir, fileName));
    } finally {
      try { await cdp.evaluate('window.__teleop?.restoreVisualLook ? window.__teleop.restoreVisualLook() : null'); } catch (e) {}
    }
    const framing = seq.framing;
    const audit = seq.audit;
    const state = seq.state;
    const capture = seq.capture;
    const framingFallback = !(framing && framing.ok) || !!capture.fallback;
    result.visual = result.visual || { entries: [], warnings: [] };
    result.visual.entries = result.visual.entries || [];
    result.visual.entries.push({
      scenario: result.scenario, name: 'failure-current', screenshot: fileName,
      view: 'inspection',
      capturedAt: new Date().toISOString(),
      viewport: { width: opts.viewportWidth, height: opts.viewportHeight, deviceScaleFactor: 1 },
      state: { activeTab: state?.panel?.activeTab || null, scheme: state?.panel?.scheme || null,
        mappingOpen: !!state?.panel?.mappingOpen },
      metadata: { failure: true, producedBy: 'real',
        how: 'automatic failure capture of the live page at scenario abort; not part of the required set',
        ...(framingFallback ? { framingFallback: capture.fallback || 'framing-unavailable' } : {}) },
      framing: { ...(framing || { ok: false }), view: 'inspection', capture,
        postCapture: seq.postCapture || null },
      layout: audit || {},
      layoutWarnings: audit?.warnings || [],
      recapture: false,
    });
  } catch (e) {
    result.visual = result.visual || { entries: [], warnings: [] };
    result.visual.captureError = String(e && e.message);
  }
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

  // Physical-regression evidence (Quest 3 Alternative grip clutch): a grip
  // press must read enabled AND move the arm. The suite asserts enabled:true
  // + travel over this window from the server JSONL/dispatch, not page state.
  {
    const m0 = (await h.readState()).sequence;
    for (let i = 1; i <= 4; i++) {
      const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
      await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
      await sleep(120);
    }
    const m1 = (await h.readState()).sequence;
    phaseSeq(result, 'alt_grip_move', m0, m1,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }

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
  // Horizontal analog thumbstick roll while grip-engaged (Alternative maps
  // thumbstick_x to wrist_roll_analog; physical trigger stays 0.5 unused).
  {
    const r0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', 1.0, 0)`);
    await h.waitFor(async () => {
      const q = await h.readState();
      return Math.abs(q.hands.right.physical.joystickX - 1.0) < 1e-9;
    }, { desc: 'alt stick poll 1.0' });
    await sleep(650);
    const r1 = (await h.readState()).sequence;
    const rollOut = (await h.readState()).hands.right.resolved.joystickX;
    if (Math.abs(rollOut - 1.0) > 1e-9) fail(result, 'alt stick resolver mismatch', { rollOut });
    await h.ev(`window.__teleop.stick('right', 0, 0)`);
    await sleep(200);
    phaseSeq(result, 'alt_roll', r0, r1,
      { enabled: true, trigger: 0.5, joystickX: 1.0, rollNegative: true });
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(250);
}

async function ensureCustomClutch(h, result) {
  // Row-based Clutch UX (NON-DESTRUCTIVE): open the editor via the nav row,
  // cycle the Trigger row to Clutch (transient two-Clutch draft: the Grip
  // holder is untouched), then cycle the Grip row away to None (Grip:
  // engage -> Gripper Analog -> None), then commit with exactly one Apply.
  await h.setScheme('Custom');
  await openMappingIfNeeded(h);
  let s = await h.readState();
  if (!s.panel.mappingOpen) throw new Error('mapping modal did not open: ' + JSON.stringify(s.panel));
  await h.tapMappingRowUntil('trigger', 'Clutch');
  await h.tapMappingRowToLabel('Grip:', 'Grip: None');
  s = await h.readState();
  const holders = Object.keys((((s.panel || {}).draft || {}).bindings) || {})
    .filter((k) => s.panel.draft.bindings[k] === 'engage');
  if (holders.length !== 1 || holders[0] !== 'trigger') {
    throw new Error('non-destructive clutch setup did not end on Trigger alone: '
      + JSON.stringify(holders));
  }
  s = await h.applyMapping('Custom');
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
  // Grip-probe readout (diagnostic exposure for hardware testers, default
  // OFF in production): opt in at runtime before touching the probe, then
  // press the now-unbound grip once and capture window.__telerobotGripProbe.
  // Under the trigger-clutch map grip must NOT engage; the probe snapshot
  // itself is asserted shape-only suite-side.
  await h.ev('window.__telerobotGripProbeEnabled = true');
  await h.ev(`window.__teleop.grip('right', true)`);
  await sleep(250);
  let g = await h.readState();
  if (g.hands.right.engaged) fail(result, 'unbound grip engaged under trigger clutch', g.hands.right);
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(250);
  result.snapshots.gripProbe = await h.ev('window.__teleop.gripProbe()');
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
  let noAutoOpenEngaged = true;
  const ack0 = await h.ev('window.__teleop.ackCount()');
  const w0 = s.sequence;
  await h.clickRow('Control Scheme:', { prefix: true });
  await h.waitAcks(ack0 + 1);
  s = await h.settle();
  const w1 = s.sequence;
  if (s.hands.right.engaged) fail(result, 'engaged switch did not force release', s.hands.right);
  if (s.panel.scheme !== 'Alternative') fail(result, 'switch did not reach Alternative', s.panel);
  if (s.panel.mappingOpen) {
    noAutoOpenEngaged = false;
    fail(result, 'engaged scheme switch auto-opened the editor', s.panel);
  }
  phaseSeq(result, 'switch_engaged_std_alt', w0, w1, { hold: true });
  result.snapshots.switch1 = { acks: s.acks.slice(-2) };
  // Arc baseline starts AFTER the first apply+ack: manager runtime
  // hydrates from authoritative broadcasts, so a pre-switch capture is
  // still empty (vacuous undefined-vs-value mismatch). The server-side
  // switch:arc-survive check independently covers every acked apply.
  const arcBefore = (await h.readState()).runtime || {};
  if (arcBefore.natural_wrist_arc === undefined) {
    fail(result, 'Arc baseline not hydrated after first switch', arcBefore);
  }

  // Disengaged switches: Alternative -> Custom -> Standard. 6-row model:
  // scheme cycling NEVER auto-opens the editor (only the nav row opens
  // it); assert the editor stays closed across every switch.
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);
  let noAutoOpen = noAutoOpenEngaged;
  for (const target of ['Custom', 'Standard']) {
    const a0 = await h.ev('window.__teleop.ackCount()');
    const v0 = (await h.readState()).sequence;
    await h.clickRow('Control Scheme:', { prefix: true });
    await h.waitAcks(a0 + 1);
    let q = await h.settle();
    if (q.panel.mappingOpen) {
      noAutoOpen = false;
      fail(result, `scheme switch to ${target} auto-opened the editor`, q.panel);
      q = await h.backFromMapping();
      q = await h.settle();
    }
    const v1 = q.sequence;
    if (q.panel.scheme !== target) fail(result, `switch did not reach ${target}`, q.panel);
    phaseSeq(result, `switch_disengaged_to_${target.toLowerCase()}`, v0, v1, { hold: true });
    await sleep(450);
  }
  const arcAfter = (await h.readState()).runtime || {};
  result.snapshots.arcSurvive = {
    before: { arc: arcBefore.natural_wrist_arc },
    after: { arc: arcAfter.natural_wrist_arc },
  };
  if (arcBefore.natural_wrist_arc !== arcAfter.natural_wrist_arc) {
    fail(result, 'Arc value did not survive scheme switches', result.snapshots.arcSurvive);
  }
  result.snapshots.schemeNoAutoOpen = noAutoOpen;
}

async function draftBindingsSnapshot(h) {
  const s = await h.readState();
  return JSON.parse(JSON.stringify((((s.panel || {}).draft || {}).bindings) || {}));
}

async function tapRowNonDestructive(h, result, record, input) {
  // One NON-DESTRUCTIVE row tap: exactly the tapped row's binding may
  // change; the other five rows must be byte-identical before/after.
  // Transient 0-Clutch and 2-Clutch drafts are legal intermediate states
  // (red block, Apply disabled) and are recorded, never failed here.
  // Fail FAST when no open draft exists (editor closed or a connection
  // flap discarded it mid-build): tapping on would no-op and spin.
  record.transitions = record.transitions || [];
  const preTap = await h.readState();
  if (!preTap.panel || !preTap.panel.mappingOpen || !preTap.panel.draft) {
    record.transitions.push({ tapped: input, before: null, after: null,
      changed: [], onlyTappedChanged: false, noDraft: true });
    fail(result, `row tap on ${input} with no open draft (editor closed or draft discarded mid-build)`,
      { mappingOpen: !!(preTap.panel && preTap.panel.mappingOpen),
        connected: preTap.connected, sequence: preTap.sequence });
    return null;
  }
  const before = await draftBindingsSnapshot(h);
  await h.tapMappingRow(mappingRowPrefixFor(input), 1);
  const after = await draftBindingsSnapshot(h);
  const changed = Object.keys(after).filter((k) => after[k] !== before[k]);
  const holdersAfter = Object.keys(after).filter((k) => after[k] === 'engage');
  const ok = changed.length === 1 && changed[0] === input;
  record.transitions.push({ tapped: input, before, after, changed,
    holdersAfter, onlyTappedChanged: !!ok });
  if (!ok) {
    fail(result, `row tap on ${input} changed another row`,
      { before, after, changed });
  }
  return after;
}

async function moveClutchNonDestructive(h, result, record, target, maxTaps = 24) {
  // Non-destructive clutch homing: cycle the target row toward Clutch and
  // cycle any OTHER Clutch holder away, one recorded tap at a time, until
  // exactly the target row holds engage. Every tap must change only its own
  // row (tapRowNonDestructive asserts + records); transient 0/2-Clutch
  // states are expected mid-walk.
  record.transitions = record.transitions || [];
  for (let i = 0; i < maxTaps; i++) {
    const draft = await draftBindingsSnapshot(h);
    if (!draft || Object.keys(draft).length === 0) {
      fail(result, `clutch homing to ${target} found no open draft (editor closed or draft discarded mid-build)`,
        {});
      return null;
    }
    const holders = Object.keys(draft).filter((k) => draft[k] === 'engage');
    if (holders.length === 1 && holders[0] === target) return target;
    if (draft[target] !== 'engage') {
      await tapRowNonDestructive(h, result, record, target);
    } else {
      const other = holders.filter((k) => k !== target)[0];
      if (!other) {
        fail(result, `clutch homing stuck without another holder (target ${target})`,
          { draft });
        return null;
      }
      await tapRowNonDestructive(h, result, record, other);
    }
  }
  fail(result, `clutch never homed to ${target}`, {});
  return null;
}

function mappingRowPrefixFor(input) {
  const base = {
    grip: 'Grip', trigger: 'Trigger', face_primary: 'A / X',
    face_secondary: 'B / Y', thumbstick_y: 'Thumbstick Up / Down',
    thumbstick_x: 'Thumbstick Left / Right',
  }[input];
  return (base || String(input)) + ':';
}

async function tryApplyExpectBlocked(h) {
  // Apply on an invalid draft (0 or 2+ Clutches): the Apply affordance is
  // disabled (greyed, non-interactive), so the press attempt must send
  // nothing (zero new acks/states) and the editor stays open with the red
  // inline reason. The disabled Apply is read page-side (not inferred).
  const ack0 = await h.ev('window.__teleop.ackCount()');
  const st0 = await h.ev('window.__teleop.stateCount()');
  const applyBefore = await h.ev('window.__teleop.mappingApplyState()');
  const res = await h.ev(`window.__teleop.clickMappingButton('Apply', 150)`, true);
  await sleep(600);
  const s = await h.readState();
  const ack1 = await h.ev('window.__teleop.ackCount()');
  const st1 = await h.ev('window.__teleop.stateCount()');
  const applyAfter = await h.ev('window.__teleop.mappingApplyState()');
  return {
    fired: !!(res && res.ok && res.fired),
    acksSame: ack1 === ack0, statesSame: st1 === st0,
    stillOpen: !!s.panel.mappingOpen,
    status: s.panel.mappingStatus || null,
    notice: s.panel.mappingNotice || null,
    applyDisabled: !!(applyBefore && applyBefore.disabled),
    applyDisabledAfter: !!(applyAfter && applyAfter.disabled),
  };
}

async function mappingApplyAffordance(h) {
  // Read-only Apply affordance snapshot for warning-state assertions
  // (duplicates / mixed analog+button keep Apply enabled).
  return h.ev('window.__teleop.mappingApplyState()');
}

async function assertDirtyValidApply(h, result, name) {
  // A dirty valid draft (duplicates / mixed analog+button included) must
  // read the amber 'Unsaved changes — Apply to save' status with Apply
  // enabled. Returns the pre-Apply lines for the map record.
  const pre = await h.readState();
  const afford = await mappingApplyAffordance(h);
  const preStatus = pre.panel.mappingStatus || null;
  const preNotice = pre.panel.mappingNotice || null;
  const applyEnabled = !!afford && afford.disabled === false;
  if (preStatus !== 'Unsaved changes — Apply to save') {
    fail(result, name + ': dirty-valid status is not the unsaved line',
      { status: preStatus });
  }
  if (!applyEnabled) {
    fail(result, name + ': Apply is not enabled on the dirty-valid draft', afford);
  }
  return { preStatus, preNotice, applyEnabled };
}

async function scen_browser_invalid_fallback(h, result, opts) {
  // NON-DESTRUCTIVE Custom editing (no clutch selector anywhere): Clutch is
  // a normal action on eligible rows (grip/trigger/faces) — cycling or
  // editing a row NEVER changes another row, so intermediate drafts may
  // transiently hold zero or two Clutches. Exactly-one-Clutch is the only
  // hard rule: 0 holders ask for a Clutch ('Choose one Clutch before
  // applying'), 2+ name the conflict ('Clutch is assigned to multiple
  // controls'); both show the red reason with Apply disabled (greyed,
  // non-interactive) and zero sends. Duplicate non-Clutch actions and mixed
  // analog+button pairings are legal (amber 'Warning: …' notice, Apply
  // stays enabled). Proves: single 'Custom Controller Mapping  >' nav entry
  // with no 'Edit Mapping'/'Teleoperation' text; exactly 6 editor rows with
  // no old direction labels and no 'Clutch Input:' selector text; exactly
  // one '— Clutch' holder row on open; a single-tap-per-row cycling walk in
  // which ONLY the tapped row changes at every step (other five rows
  // byte-identical, transient 0/2-Clutch states included); two-Clutch block
  // + repair; zero-Clutch block + repair + exactly one Apply; tab discard
  // x3 (General/Recording/Control) with zero applies and unchanged applied
  // mapping. The backend never sees an invalid draft (zero warnings, no
  // fallback apply). Server-side fallback-on-invalid-external-input stays
  // covered by b7_invalid_fallback.
  await h.ensureConnected();
  await h.setScheme('Custom');
  await openMappingIfNeeded(h);
  let s = await h.readState();
  if (!s.panel.mappingOpen) throw new Error('mapping modal did not open');
  const v0 = s.sequence;
  const acksBefore = await h.ev('window.__teleop.ackCount()');
  const statesBefore = await h.ev('window.__teleop.stateCount()');
  const clutchEnforced = {};
  // 0. Nav audit: exactly one mapping nav entry, no 'Edit Mapping' text,
  // no 'Teleoperation' text (Quest title removed).
  clutchEnforced.navAudit = await h.ev('window.__teleop.navAudit()');
  if (!clutchEnforced.navAudit || clutchEnforced.navAudit.navCount !== 1) {
    fail(result, 'mapping nav entry is not exactly one', clutchEnforced.navAudit);
  }
  if ((clutchEnforced.navAudit.editMappingHits || []).length !== 0) {
    fail(result, "'Edit Mapping' text still present", clutchEnforced.navAudit);
  }
  if ((clutchEnforced.navAudit.teleopHits || []).length !== 0) {
    fail(result, "'Teleoperation' text still present", clutchEnforced.navAudit);
  }
  // 1. 6-row editor inventory: exactly the 6 binding rows, all visible, no
  // old thumbstick-direction labels, and no 'Clutch Input:' selector text
  // anywhere (single Clutch representation).
  clutchEnforced.inventory = await h.mappingEditorInventory();
  const inv = clutchEnforced.inventory;
  if (!inv.open || inv.rows.length !== 6 || inv.rows.some((r) => !r.label)) {
    fail(result, 'mapping editor is not exactly 6 rows', inv);
  }
  const allTexts = (inv.labels || []).map((t) => String(t));
  clutchEnforced.selectorAbsent = !allTexts.some((t) => t.indexOf('Clutch Input:') !== -1);
  if (!clutchEnforced.selectorAbsent) {
    fail(result, "'Clutch Input:' selector still present", inv.labels);
  }
  const oldDirectionLabels = allTexts.filter((t) =>
    t === 'Thumbstick Up:' || t === 'Thumbstick Down:'
    || t === 'Thumbstick Left:' || t === 'Thumbstick Right:'
    || t.indexOf('Thumbstick Horizontal') === 0);
  clutchEnforced.oldDirectionLabels = oldDirectionLabels;
  if (oldDirectionLabels.length !== 0) {
    fail(result, 'old thumbstick-direction rows still present', oldDirectionLabels);
  }
  // 2. Exactly one holder row with the '— Clutch' suffix, matching the
  // draft; a pristine draft reads the quiet 'No unsaved changes' status.
  const holderLabels = allTexts.filter((t) => t.indexOf('— Clutch') !== -1);
  clutchEnforced.holderLabels = holderLabels;
  clutchEnforced.holderStart = await h.mappingHolderInput();
  const draftStart = (await h.readState()).panel.draft || {};
  const engagesStart = Object.keys(draftStart.bindings || {})
    .filter((k) => draftStart.bindings[k] === 'engage');
  clutchEnforced.singleHolder = holderLabels.length === 1
    && engagesStart.length === 1 && engagesStart[0] === clutchEnforced.holderStart;
  if (!clutchEnforced.singleHolder) {
    fail(result, 'editor does not show exactly one Clutch holder', {
      holderLabels, engages: engagesStart, holder: clutchEnforced.holderStart,
    });
  }
  clutchEnforced.pristineStatus = (await h.readState()).panel.mappingStatus || null;
  if (clutchEnforced.pristineStatus !== 'No unsaved changes') {
    fail(result, 'pristine draft status is not the quiet line', {
      status: clutchEnforced.pristineStatus,
    });
  }
  // Probe default-OFF silence: this scenario never opts in, so the
  // production snapshot accessor must be absent (no logs, no exposure).
  clutchEnforced.probeSilence = await h.ev('window.__teleop.gripProbe()');
  if (clutchEnforced.probeSilence && clutchEnforced.probeSilence.present === true) {
    fail(result, 'grip probe exposed without opt-in (production must be silent)',
      clutchEnforced.probeSilence);
  }
  // 3. NON-DESTRUCTIVE cycling walk: one tap on each of the six rows. Every
  // tap must change ONLY the tapped row (the other five byte-identical),
  // including transient 0-Clutch and 2-Clutch drafts (tapRowNonDestructive
  // asserts + records before/after per tap).
  clutchEnforced.transitions = [];
  for (const input of ['grip', 'trigger', 'face_primary', 'face_secondary',
    'thumbstick_y', 'thumbstick_x']) {
    await tapRowNonDestructive(h, result, clutchEnforced, input);
  }
  clutchEnforced.walkNonDestructive = (clutchEnforced.transitions || [])
    .every((t) => t.onlyTappedChanged);
  if (!clutchEnforced.walkNonDestructive || clutchEnforced.transitions.length !== 6) {
    fail(result, 'cycling walk was not non-destructive at every step',
      clutchEnforced.transitions);
  }
  // 3b. Layout health for the new seats (title 0.08 / inputs from 0.015 /
  // dynamic notice/status/Apply/Back): concise status/notice text, ordered
  // seats with no overlap, no clipped rows.
  clutchEnforced.layout = await h.ev('window.__teleop.layoutAudit()');
  // 4. Two Clutches: home the clutch to Grip non-destructively, pin the
  // Trigger row to None, then tap Trigger once -> Grip + Trigger both hold
  // Clutch. The draft must show the red 'Clutch is assigned to multiple
  // controls' block with Apply disabled (page-side), and the Apply attempt
  // must send zero (editor stays open).
  {
    const homing = { transitions: [] };
    await moveClutchNonDestructive(h, result, homing, 'grip');
    clutchEnforced.transitions.push(...(homing.transitions || []));
    await h.tapMappingRowToLabel('Trigger:', 'Trigger: None');
    const preTwo = await draftBindingsSnapshot(h);
    if (preTwo.grip !== 'engage' || preTwo.trigger !== 'none') {
      fail(result, 'two-clutch setup did not reach Grip=Clutch + Trigger=None', preTwo);
    }
    await tapRowNonDestructive(h, result, clutchEnforced, 'trigger');
    await sleep(450);
    const twoDraft = await draftBindingsSnapshot(h);
    clutchEnforced.twoClutchDraft = twoDraft;
    if (twoDraft.grip !== 'engage' || twoDraft.trigger !== 'engage') {
      fail(result, 'Trigger tap did not create the two-Clutch draft', twoDraft);
    }
    const twoProbe = await tryApplyExpectBlocked(h);
    clutchEnforced.twoClutchProbe = twoProbe;
    clutchEnforced.twoClutchBlocked = twoProbe.acksSame === true
      && twoProbe.statesSame === true && twoProbe.stillOpen === true
      && twoProbe.applyDisabled === true
      && typeof twoProbe.status === 'string'
      && twoProbe.status.indexOf('Clutch is assigned to multiple controls') !== -1;
    if (!clutchEnforced.twoClutchBlocked) {
      fail(result, 'two-Clutch draft did not red-block with Apply disabled', twoProbe);
    }
    // Cycle Trigger away once (Clutch -> Gripper Analog): the draft is
    // valid immediately and Grip is still Clutch (only the tapped row
    // changed — already recorded above by tapRowNonDestructive).
    await tapRowNonDestructive(h, result, clutchEnforced, 'trigger');
    await sleep(450);
    const repairedDraft = await draftBindingsSnapshot(h);
    clutchEnforced.twoClutchRepairedDraft = repairedDraft;
    const repairedAfford = await mappingApplyAffordance(h);
    clutchEnforced.twoClutchRepairedAfford = repairedAfford;
    if (repairedDraft.grip !== 'engage' || repairedDraft.trigger === 'engage') {
      fail(result, 'cycling Trigger away did not leave Grip as the only Clutch',
        repairedDraft);
    }
    if ((await h.readState()).panel.mappingStatus !== 'Unsaved changes — Apply to save'
      || !repairedAfford || repairedAfford.disabled !== false) {
      fail(result, 'repaired draft is not dirty-valid with Apply enabled',
        { status: (await h.readState()).panel.mappingStatus, afford: repairedAfford });
    }
  }
  // 5. Zero Clutches: cycle the Grip holder away once (Clutch -> Gripper
  // Analog; the Trigger row already holds Gripper Analog from step 4, so no
  // row holds Clutch). The draft must ask for a Clutch ('Choose one Clutch
  // before applying') with Apply disabled and zero sends.
  await tapRowNonDestructive(h, result, clutchEnforced, 'grip');
  await sleep(450);
  const zeroDraft = await draftBindingsSnapshot(h);
  clutchEnforced.zeroClutchDraft = zeroDraft;
  if (Object.keys(zeroDraft).some((k) => zeroDraft[k] === 'engage')) {
    fail(result, 'Grip tap did not reach the zero-Clutch draft', zeroDraft);
  }
  const invalidProbe = await tryApplyExpectBlocked(h);
  clutchEnforced.invalidProbe = invalidProbe;
  clutchEnforced.invalidBlocked = invalidProbe.acksSame === true
    && invalidProbe.statesSame === true && invalidProbe.stillOpen === true
    && invalidProbe.applyDisabled === true
    && typeof invalidProbe.status === 'string'
    && invalidProbe.status.indexOf('Choose one Clutch before applying') !== -1;
  if (!clutchEnforced.invalidBlocked) {
    fail(result, 'zero-Clutch draft did not block Apply with the choose-one line',
      invalidProbe);
  }
  // 6. Zero backend traffic across the whole edit walk (until the repair
  // Apply below).
  s = await h.settle();
  const acksAfterEdits = await h.ev('window.__teleop.ackCount()');
  const statesAfterEdits = await h.ev('window.__teleop.stateCount()');
  clutchEnforced.acksBefore = acksBefore;
  clutchEnforced.acksAfterEdits = acksAfterEdits;
  clutchEnforced.statesBefore = statesBefore;
  clutchEnforced.statesAfterEdits = statesAfterEdits;
  if (acksAfterEdits !== acksBefore || statesAfterEdits !== statesBefore) {
    fail(result, 'clutch edits reached the backend', clutchEnforced);
  }
  const v1 = s.sequence;
  // 7. Repair: home Clutch to Trigger non-destructively -> valid again ->
  // Apply exactly once, map effective.
  {
    const repair = { transitions: [] };
    await moveClutchNonDestructive(h, result, repair, 'trigger');
    clutchEnforced.transitions.push(...(repair.transitions || []));
    clutchEnforced.walkNonDestructive = (clutchEnforced.transitions || [])
      .every((t) => t.onlyTappedChanged);
  }
  const applyAcksBefore = await h.ev('window.__teleop.ackCount()');
  s = await h.applyMapping('Custom');
  const applyAcksAfter = await h.ev('window.__teleop.ackCount()');
  clutchEnforced.applyAcksBefore = applyAcksBefore;
  clutchEnforced.applyAcksAfter = applyAcksAfter;
  if (applyAcksAfter !== applyAcksBefore + 1) {
    fail(result, 'Apply did not produce exactly one apply', clutchEnforced);
  }
  {
    const bindings = (s.hands.right.effective || {}).bindings || {};
    if (s.hands.right.effective?.scheme !== 'Custom' || bindings.trigger !== 'engage'
        || s.hands.right.fallback) {
      fail(result, 'clutch map not effective after Apply', s.hands.right.effective);
    }
  }
  phaseSeq(result, 'clutch_edit_hold', v0, v1, { hold: true });
  // 8. Tab discard x3: unapplied edits are discarded by switching tabs (no
  // sends); the applied mapping is unchanged; returning to Control shows
  // the normal page. Tabs stay usable while the mapping sub-page is open.
  // The editor is always (re)opened from the Control tab, where the nav
  // row lives: a nav press from another tab fires without opening (open
  // runs only from Control; observed 3x with emission but no open-entry,
  // no conn events, no errors — reported as the general-tab nav anomaly),
  // so each iteration returns to Control first. The return trip itself is
  // covered by the same zero-apply window.
  clutchEnforced.tabDiscard = [];
  for (const tab of ['General', 'Recording', 'Control']) {
    const preTab = await h.readState();
    const ackT0 = await h.ev('window.__teleop.ackCount()');
    const stT0 = await h.ev('window.__teleop.stateCount()');
    if ((preTab.panel && preTab.panel.activeTab) !== 'control') {
      await h.clickRow('Control');
      await sleep(500);
    }
    await openMappingIfNeeded(h);
    const appliedBefore = JSON.stringify((await h.readState()).panel.bindings || null);
    await h.tapMappingRow('Grip:', 1);
    await sleep(450);
    const dirtyStatus = (await h.readState()).panel.mappingStatus || null;
    await h.clickRow(tab);
    await sleep(500);
    const after = await h.readState();
    const ackT1 = await h.ev('window.__teleop.ackCount()');
    const stT1 = await h.ev('window.__teleop.stateCount()');
    const appliedAfter = JSON.stringify(after.panel.bindings || null);
    const rec = { tab, dirtyStatus, mappingOpen: !!after.panel.mappingOpen,
      activeTab: after.panel.activeTab || null,
      acksSame: ackT1 === ackT0, statesSame: stT1 === stT0,
      appliedUnchanged: appliedAfter === appliedBefore };
    clutchEnforced.tabDiscard.push(rec);
    if (after.panel.mappingOpen !== false) {
      fail(result, `tab ${tab} did not discard the draft`, rec);
    }
    if (rec.acksSame !== true || rec.statesSame !== true) {
      fail(result, `tab ${tab} discard reached the backend`, rec);
    }
    if (rec.appliedUnchanged !== true) {
      fail(result, `tab ${tab} discard changed the applied mapping`, rec);
    }
  }
  {
    const back = await h.readState();
    if (back.panel.activeTab !== 'control' || back.panel.mappingOpen !== false) {
      fail(result, 'returning to Control did not show the normal page', back.panel);
    }
    // The normal page reopens pristine: no unsaved changes.
    await openMappingIfNeeded(h);
    const reopened = (await h.readState()).panel.mappingStatus || null;
    clutchEnforced.reopenedStatus = reopened;
    if (reopened !== 'No unsaved changes') {
      fail(result, 'reopened editor is not pristine', { status: reopened });
    }
    await h.backFromMapping();
  }
  result.snapshots.clutchEnforced = clutchEnforced;
}

async function scen_browser_ui_precedence(h, result, opts) {
  await h.ensureConnected();
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  // Harmless rows to click (each click sends real settings + ack). Prefix
  // match: Smooth/Scale cycle their exact label on every fired click, so an
  // exact label is valid only once; the prefixes always resolve to the same
  // always-enabled, always-visible Control rows in every scheme/mapping.
  // Trigger/Grip Speed are excluded by design: Trigger is disabled whenever
  // the effective map lacks gripper_analog and Grip Speed hides with no
  // gripper motion (both are intended product behavior, not harness targets).
  const clickTargets = ['Smooth:', 'Workspace Scale:', 'Smooth:', 'Workspace Scale:'];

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
      `window.__teleop.pointAndClick(${JSON.stringify(label)}, {prefix: true, holdMs: 300})`, true);
    if (!click || !click.ok || !click.fired) {
      try { await h.ev(`window.__teleop.uiHoldEnd({cancel: true})`, true); } catch (e) {}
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

  // grip source (physical-regression case): grip-engage is NEVER suppressed
  // by a UI interaction in any scheme. Engage with grip under Alternative,
  // run a real UI click while held, and keep moving: the hand must stay
  // engaged + enabled and the arm must move (the suite asserts enabled:true
  // + travel over the window from the server JSONL, not just page state).
  // No fresh press is needed afterwards.
  await h.setScheme('Alternative');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  await gripHold();
  await h.settle({ minFrames: 3 });
  {
    const s0 = await h.readState();
    if (!s0.hands.right.engaged) fail(result, 'grip: engage input did not engage', s0.hands.right);
    const w0 = s0.sequence;
    const click = await h.ev(
      `window.__teleop.pointAndClick(${JSON.stringify(clickTargets[0])}, {prefix: true, holdMs: 300})`, true);
    if (!click || !click.ok || !click.fired) fail(result, 'grip: UI click did not fire', click);
    if (click.holdState?.hands?.right?.engaged !== true) {
      fail(result, 'grip: disengaged during UI interaction (must stay engaged)',
        click.holdState?.hands?.right);
    }
    for (let i = 1; i <= 4; i++) {
      const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
      await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
      await sleep(120);
    }
    const s1 = await h.readState();
    if (!s1.hands.right.engaged) fail(result, 'grip: disengaged after UI click + motion', s1.hands.right);
    phaseSeq(result, 'grip_ui_active', w0, s1.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
    await gripRelease();
    await sleep(200);
    result.snapshots.grip = { clickLabel: clickTargets[0], fired: click.fired };
  }

  // stale-lease source: seed stranded manager entries the way a dropped
  // release/leave event leaves them (begin with no matching end), with the
  // physical trigger released. The poll lease must drain both sets; grip
  // engage must then work and move the arm (the suite asserts the drain
  // window holds and the re-engaged window is enabled:true + moving,
  // against the real backend JSONL/dispatch).
  {
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
    await h.settle({ minFrames: 3 });
    // Single evaluate: two CDP round-trips let a poll tick drain the first
    // seeded set before the size check reads it (flaky 'strand seeding
    // failed'). The IIFE runs atomically on the page — no poll timer can
    // interleave between the two begins and the size read.
    const seeded = await h.ev(`(() => {
      window.webSocketManager.beginUiButtonInteraction('stranded-synthetic-button');
      window.webSocketManager.beginUiGrabInteraction('stranded-synthetic-grab');
      const m = window.webSocketManager;
      return { uiButtons: m && m._uiButtonInteractions ? m._uiButtonInteractions.size : null,
        uiGrabs: m && m._uiGrabInteractions ? m._uiGrabInteractions.size : null };
    })()`);
    let u = await h.readState();
    if (!(seeded && seeded.uiButtons > 0 && seeded.uiGrabs > 0)) {
      fail(result, 'stale: strand seeding failed', seeded);
    }
    const d0 = u.sequence;
    await sleep(400);
    u = await h.readState();
    if (u.uiButtons !== 0 || u.uiGrabs !== 0) {
      fail(result, 'stale: poll lease did not drain stranded entries',
        { uiButtons: u.uiButtons, uiGrabs: u.uiGrabs });
    }
    phaseSeq(result, 'stale_lease_drained', d0, u.sequence, { enabled: false, hold: true });
    await gripHold();
    await h.settle({ minFrames: 3 });
    u = await h.readState();
    if (!u.hands.right.engaged) fail(result, 'stale: grip did not engage after lease drain', u.hands.right);
    const m0 = u.sequence;
    for (let i = 1; i <= 4; i++) {
      const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
      await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
      await sleep(120);
    }
    u = await h.readState();
    phaseSeq(result, 'stale_lease_reengaged', m0, u.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
    await gripRelease();
    await sleep(200);
    result.snapshots.stale = { drained: true };
  }

  // trigger source (Custom clutch): open the editor via the nav row, cycle
  // the Trigger row to Clutch (NON-DESTRUCTIVE: the Grip holder is
  // untouched, transient two-Clutch draft), then cycle the Grip row away to
  // None, Apply once.
  await h.setScheme('Custom');
  await openMappingIfNeeded(h);
  await h.tapMappingRowUntil('trigger', 'Clutch');
  await h.tapMappingRowToLabel('Grip:', 'Grip: None');
  let s = await h.readState();
  {
    const holders = Object.keys((((s.panel || {}).draft || {}).bindings) || {})
      .filter((k) => s.panel.draft.bindings[k] === 'engage');
    if (holders.length !== 1 || holders[0] !== 'trigger') {
      throw new Error('trigger-clutch setup did not end on Trigger alone: '
        + JSON.stringify(holders));
    }
  }
  s = await h.applyMapping('Custom');
  s = await h.readState();
  if (s.hands.right.effective?.bindings?.trigger !== 'engage') {
    throw new Error('trigger-clutch map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  const trigHold = () => h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  const trigRelease = () => h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await suppressCase('trigger', trigHold, trigHold, trigRelease, clickTargets[1]);

  // A/X source: open the editor via the nav row, cycle the A / X row to
  // Clutch (transient two-Clutch draft), then cycle the Trigger holder away
  // to None (NON-DESTRUCTIVE: no row clears itself), Apply once.
  await openMappingIfNeeded(h);
  await h.tapMappingRowUntil('face_primary', 'Clutch');
  await h.tapMappingRowToLabel('Trigger:', 'Trigger: None');
  s = await h.applyMapping('Custom');
  s = await h.readState();
  if (s.hands.right.effective?.bindings?.face_primary !== 'engage') {
    throw new Error('A-engage map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  const aHold = () => h.ev(`window.__teleop.press('right', 'primary', true)`);
  const aRelease = () => h.ev(`window.__teleop.press('right', 'primary', false)`);
  await suppressCase('face_primary', aHold, aHold, aRelease, clickTargets[2]);

  // B/Y source: open the editor via the nav row, cycle the B / Y row to
  // Clutch (transient two-Clutch draft), then cycle the A / X holder away
  // to None (no thumbstick row can hold engage), Apply once.
  await openMappingIfNeeded(h);
  await h.tapMappingRowUntil('face_secondary', 'Clutch');
  await h.tapMappingRowToLabel('A / X:', 'A / X: None');
  s = await h.applyMapping('Custom');
  s = await h.readState();
  if (s.hands.right.effective?.bindings?.face_secondary !== 'engage') {
    throw new Error('B-engage map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  const bHold = () => h.ev(`window.__teleop.press('right', 'secondary', true)`);
  const bRelease = () => h.ev(`window.__teleop.press('right', 'secondary', false)`);
  await suppressCase('face_secondary', bHold, bHold, bRelease, clickTargets[3]);
}

// ---------------------------------------------------------------------------
// browser_custom_matrix shared builders (Custom maps only; presets stay
// covered by browser_standard / browser_alternative).
// ---------------------------------------------------------------------------
async function openMappingIfNeeded(h) {
  // Nav-only opener (6-row model): the single 'Custom Controller Mapping  >'
  // nav row is the ONLY way to open the editor. Scheme cycling never
  // auto-opens it and the old Custom-only 'Edit Mapping' row is removed.
  let s = await h.readState();
  if (!s.panel.mappingOpen) {
    await h.clickRow('Custom Controller Mapping  >');
    await sleep(500);
    s = await h.readState();
  }
  if (!s.panel.mappingOpen) {
    // Attribution evidence: nav-button affordance (exact-label matches
    // scene-wide, disabled/visible of the mapping-nav element), tab,
    // draft, connection-observer log. A fired-but-unopened nav press
    // means the handler ran yet mappingOpen did not stick.
    const navDiag = await h.ev(`(() => {
      try {
        const els = document.querySelectorAll('[vr-button]');
        const matches = [];
        for (let i = 0; i < els.length; i++) {
          const c = els[i].components && els[i].components['vr-button'];
          if (c && c.data && c.data.text === 'Custom Controller Mapping  >') {
            let vis = true;
            try { vis = els[i].getAttribute('visible') !== false; } catch (e) {}
            matches.push({ disabled: !!c.data.disabled, visible: vis });
          }
        }
        const pel = document.querySelector('#websocket-panel');
        const p = pel && pel.components ? pel.components['websocket-panel'] : null;
        let groupVis = null;
        try { groupVis = p && p.mappingGroup ? p.mappingGroup.getAttribute('visible') : null; } catch (e) {}
        return { matches, groupVis,
          calibrationOpen: !!(p && p.calibrationOpen), keypadOpen: !!(p && p.keypadOpen) };
      } catch (e) { return { error: String(e && e.message) }; }
    })()`);
    const connLog = await h.ev('window.__teleop.connLog()');
    const navLog = await h.ev('window.__teleop.navLog()');
    throw new Error('mapping modal did not open via nav: panel=' + JSON.stringify(s.panel) +
      ` navDiag=${JSON.stringify(navDiag)} connLog=${JSON.stringify(connLog)}` +
      ` navLog=${JSON.stringify(navLog)}`);
  }
  if (!s.panel.draft) {
    const connLog = await h.ev('window.__teleop.connLog()');
    throw new Error('mapping modal opened with no draft (seed failed or discard raced the open): ' +
      JSON.stringify(s.panel) + ` connLog=${JSON.stringify(connLog)}`);
  }
  return s;
}

async function buildCustomMap(h, result, name, clutchInput, rows, holdName) {
  // One Custom map via real row cycling + real Apply. clutchInput is the
  // binding-row id ('grip' | 'trigger' | 'face_primary' | 'face_secondary');
  // rows are [inputId, actionText] pairs for the NON-CLUTCH rows and must
  // cover every other row (endpoint-based, seed-independent). NON-DESTRUCTIVE
  // product rule: row cycling passes THROUGH engage on eligible rows (a
  // transient two-Clutch draft — legal mid-build, Apply stays disabled
  // until repaired), so the clutch is homed LAST via
  // moveClutchNonDestructive (which also cycles any stale holder away) and
  // the full 6-key draft is asserted before Apply. Also asserts the dirty
  // status line reads 'Unsaved changes — Apply to save' and Apply is
  // enabled. Records the effective/fallback evidence for the suite;
  // optionally records a hold window spanning the whole build.
  const w0 = (await h.readState()).sequence;
  await openMappingIfNeeded(h);
  for (const [input, action] of rows) {
    await h.tapMappingRowUntil(input, action);
  }
  const homing = { transitions: [] };
  await moveClutchNonDestructive(h, result, homing, clutchInput);
  const draftNow = await draftBindingsSnapshot(h);
  const wanted = {};
  for (const [input, action] of rows) {
    wanted[input] = action === 'Clutch' ? 'engage' : actionLabelToAction(action);
  }
  wanted[clutchInput] = 'engage';
  const mismatch = Object.keys(wanted).filter((k) => draftNow[k] !== wanted[k]);
  if (mismatch.length !== 0) {
    fail(result, name + ': draft does not match the intended map before Apply',
      { draft: draftNow, wanted, mismatch });
  }
  // Capture the pre-Apply affordance HERE: Apply closes the modal and
  // clears the lines, so a post-Apply read always sees null. A dirty valid
  // draft (duplicates / mixed analog+button included) must show the amber
  // 'Unsaved changes — Apply to save' status with Apply enabled.
  const preApply = await h.readState();
  const afford = await mappingApplyAffordance(h);
  const clutchNotice = preApply.panel.mappingNotice || null;
  if (preApply.panel.mappingStatus !== 'Unsaved changes — Apply to save') {
    fail(result, name + ': dirty-valid status is not the unsaved line',
      { status: preApply.panel.mappingStatus });
  }
  if (!afford || afford.disabled !== false) {
    fail(result, name + ': Apply is not enabled on the dirty-valid draft', afford);
  }
  const s = await h.applyMapping('Custom');
  const eff = s.hands.right.effective || {};
  const rec = { name, clutch: clutchInput, effective: eff, fallback: !!s.hands.right.fallback,
    clutchNotice, preStatus: preApply.panel.mappingStatus, preNotice: clutchNotice,
    applyEnabled: afford && afford.disabled === false };
  const maps = result.snapshots.mx_maps || (result.snapshots.mx_maps = []);
  maps.push(rec);
  if (eff.scheme !== 'Custom') {
    throw new Error(name + ': map not Custom effective: ' + JSON.stringify(eff));
  }
  if (s.hands.right.fallback) {
    throw new Error(name + ': map in fallback: ' + JSON.stringify(eff));
  }
  if (holdName) {
    phaseSeq(result, holdName, w0, s.sequence, { hold: true });
  }
  return s;
}

function actionLabelToAction(label) {
  // Display action text back to the bindings action id (None included).
  const map = {
    'None': 'none', 'Gripper Analog': 'gripper_analog',
    'Gripper Open': 'gripper_open', 'Gripper Close': 'gripper_close',
    'Wrist Roll Analog': 'wrist_roll_analog', 'Wrist Roll Left': 'wrist_roll_left',
    'Wrist Roll Right': 'wrist_roll_right',
  };
  if (Object.prototype.hasOwnProperty.call(map, label)) return map[label];
  throw new Error('unknown action label: ' + label);
}

async function mxResetPose(h) {
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await sleep(120);
}

async function mxMoveX(h, steps = 4, dx = 0.008) {
  for (let i = 1; i <= steps; i++) {
    const p = [P0[0] + dx * i, P0[1], P0[2]];
    await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
    await sleep(120);
  }
}

async function mxFace(h, which, held) {
  const key = which === 'primary' ? 'primary' : 'secondary';
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ [key]: held })})`);
  await h.ev(`window.__teleop.press('right', '${key}', ${held})`);
}

async function mxWaitResolvedTrigger(h, value, desc) {
  await h.waitFor(async () => {
    const q = await h.readState();
    return Math.abs(q.hands.right.resolved.trigger - value) < 1e-9;
  }, { desc });
}

// Digital gripper pair: open input first (from the closed rest), then close
// (or close-first when the entry state is known-open, e.g. after a stick
// no-engage wiggle that leaves the gripper open). Windows carry the exact
// digital synthesis so the suite proves direction from the server JSONL
// excursion, not page state.
async function mxDigitalPair(h, result, openAct, openName, closeAct, closeName, opts) {
  opts = opts || {};
  // Lead gap: the suite attributes actions up to +0.2s past a window's last
  // frame to that window, so a digital onset immediately after a gripHold
  // move window would bleed the next phase's motion into it. Separate by
  // >200ms of held synthesis first.
  await sleep(350);
  async function oneWindow(act, name, value) {
    const w0 = (await h.readState()).sequence;
    await act(true);
    await mxWaitResolvedTrigger(h, value, name + ' synthesis');
    await sleep(450);
    const s = await h.readState();
    phaseSeq(result, name, w0, s.sequence, { enabled: true, trigger: value, joystickX: 0 });
    await act(false);
    await sleep(200);
    return s;
  }
  let s;
  if (opts.closeFirst) {
    s = await oneWindow(closeAct, closeName, 0.0);
    s = await oneWindow(openAct, openName, 1.0);
  } else {
    s = await oneWindow(openAct, openName, 1.0);
    s = await oneWindow(closeAct, closeName, 0.0);
  }
  return s;
}

async function scen_browser_custom_matrix(h, result, opts) {
  // Permanent production-code-driven regression for the physical clutch
  // failures, migrated to the 6-row row-based Clutch model (no clutch
  // selector): every map is built by cycling binding rows (Clutch is a
  // normal action on eligible rows; Grip additionally offers Gripper
  // Analog) + exactly one Apply, each asserted Custom-effective with no
  // fallback and zero `invalid control bindings` backend warnings. One
  // backend + page lifetime:
  //   A. Grip=Clutch, A/B digital gripper, Thumbstick L/R = Wrist Roll
  //      Analog; grip engage moves; A/B excursions; stick X drives
  //      joystickX with correct sign.
  //   B (regression a). NON-DESTRUCTIVE cycling: from Grip=Clutch with A/B
  //      wrist-roll + stick mappings, cycle Trigger None -> Clutch ->
  //      Gripper Analog; Grip stays Clutch and the other four rows stay
  //      byte-identical at every intermediate step (transient two-Clutch
  //      red block mid-walk). Then MX-B (Trigger clutch + digital A/B).
  //   C. NON-DESTRUCTIVE clutch walk Grip->Trigger->A/X->B/Y: EVERY single
  //      tap is snapshotted page-side and must change ONLY the tapped row
  //      (transient 0/2-Clutch drafts included). This is the real-browser
  //      regression for mappings being cleared.
  //   D. Thumbstick U/D = Gripper Analog (different clutch): stick Y drives
  //      wire trigger with up/down direction, neutral at rest.
  //   E. Thumbstick L/R = Wrist Roll Analog: stick X drives joystickX both
  //      directions.
  //   F. Grip=Clutch analog isolation + grip action cycle: probe silence
  //      while disabled, runtime opt-in, then the button[1] squeeze sweep
  //      0.0..1.0 never leaks onto the wire trigger (pinned 0.5 neutral,
  //      probe spread proves the sweep); the grip row cycles exactly
  //      None / Clutch / Gripper Analog (Open/Close absent) with no
  //      `Clutch Input:` selector (discarded via Back).
  //   G (regression b). Two Clutches (Grip+Trigger) -> red 'Clutch is
  //      assigned to multiple controls' block + Apply disabled + zero
  //      sends; cycling Trigger away repairs immediately with Grip still
  //      Clutch. Zero-Clutch -> 'Choose one Clutch before applying'.
  //      Repair + Apply once as MX-G, then drive.
  //   J. Mixed analog+button wrist roll (A/X digital + L/R analog) is an
  //      amber warning with Apply enabled; Apply succeeds as MX-J.
  //   H (regression c). Duplicate non-Clutch (Grip + L/R both Gripper
  //      Analog under a Trigger clutch) is an amber warning with Apply
  //      enabled; Apply succeeds as MX-H. Sweep 0.0/0.25/0.5/0.75/1.0
  //      (+ 2.5 malformed -> 0.5 neutral): per-action analog arbitration
  //      (last meaningful mover wins, eps 0.01) keeps the wire on the
  //      driven grip (server JSONL).
  //   I. Reference: Trigger=Gripper Analog under a grip clutch driven with
  //      the same values; the H and I wire series must match exactly (same
  //      sanitizer band, same default Trigger Direction mode).
  //   J2. No backend warnings during draft editing: the tap batches already
  //      enforce zero applies until Apply; the walk snapshot + suite JSONL
  //      count prove zero `invalid control bindings` warnings. Ack delta is
  //      exactly the 9 Applies (MX-A/B/C/D/E/G/J/H/I).
  await h.ensureConnected();
  await h.setScheme('Custom');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 5 });
  const mxWalk = { acksBefore: await h.ev('window.__teleop.ackCount()'),
    statesBefore: await h.ev('window.__teleop.stateCount()') };
  result.snapshots.mx_edit_walk = mxWalk;

  // A: Grip clutch + A/B digital gripper + L/R wrist-roll analog.
  await buildCustomMap(h, result, 'MX-A', 'grip', [
    ['trigger', 'None'],
    ['face_primary', 'Gripper Close'],
    ['face_secondary', 'Gripper Open'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'Wrist Roll Analog'],
  ]);
  await mxResetPose(h);
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  let s = await h.readState();
  if (!s.hands.right.engaged) fail(result, 'mx_a: grip did not engage', s.hands.right);
  {
    const w0 = s.sequence;
    await mxMoveX(h);
    s = await h.readState();
    phaseSeq(result, 'mx_a_grip_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  await mxDigitalPair(h, result,
    (v) => mxFace(h, 'secondary', v), 'mx_a_open_B',
    (v) => mxFace(h, 'primary', v), 'mx_a_close_A');
  for (const [x, name, joy] of [
    [1.0, 'mx_a_roll_right', 1.0],
    [-1.0, 'mx_a_roll_left', -1.0],
  ]) {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', ${x}, 0)`);
    await h.waitFor(async () => {
      const q = await h.readState();
      return Math.abs(q.hands.right.resolved.joystickX - joy) < 1e-9;
    }, { desc: name + ' roll synthesis' });
    await sleep(650);
    s = await h.readState();
    if (!s.hands.right.engaged) fail(result, name + ': disengaged mid-roll', s.hands.right);
    phaseSeq(result, name, w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: joy });
    await h.ev(`window.__teleop.stick('right', 0, 0)`);
    await sleep(200);
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);
  s = await h.readState();
  if (s.hands.right.engaged) fail(result, 'mx_a: release did not disengage', s.hands.right);

  // B (regression a: NON-DESTRUCTIVE cycling): the applied map is MX-A
  // (Grip=Clutch). Open the editor, map A/B to wrist-roll digital and keep
  // the stick mappings, then cycle the Trigger row None -> Clutch ->
  // Gripper Analog. At EVERY intermediate step only the Trigger row may
  // change — Grip stays Clutch and the other four rows stay byte-identical
  // (each tap recorded with before/after). The middle step is a transient
  // two-Clutch draft (red block, Apply disabled); the last step is valid
  // again. Then rebuild the faces as digital grippers, home the clutch to
  // Trigger non-destructively, and Apply once as MX-B.
  {
    await openMappingIfNeeded(h);
    await h.tapMappingRowUntil('face_primary', 'Wrist Roll Right');
    await h.tapMappingRowUntil('face_secondary', 'Wrist Roll Left');
    await h.tapMappingRowUntil('thumbstick_y', 'None');
    await h.tapMappingRowUntil('thumbstick_x', 'Wrist Roll Analog');
    await h.tapMappingRowToLabel('Trigger:', 'Trigger: None');
    const cycleBase = await draftBindingsSnapshot(h);
    const cycleBaseLabels = await h.ev('window.__teleop.mappingRowLabel("Grip:")');
    if (cycleBase.grip !== 'engage') {
      fail(result, 'mx_b: cycle base is not Grip=Clutch', cycleBase);
    }
    const cycle = { transitions: [], gripLabels: [cycleBaseLabels], affords: [] };
    // Step 1: None -> Clutch (transient two-Clutch draft).
    await tapRowNonDestructive(h, result, cycle, 'trigger');
    cycle.gripLabels.push(await h.ev('window.__teleop.mappingRowLabel("Grip:")'));
    cycle.affords.push(await mappingApplyAffordance(h));
    // Step 2: Clutch -> Gripper Analog (valid again).
    await tapRowNonDestructive(h, result, cycle, 'trigger');
    cycle.gripLabels.push(await h.ev('window.__teleop.mappingRowLabel("Grip:")'));
    cycle.affords.push(await mappingApplyAffordance(h));
    const cycleEnd = await draftBindingsSnapshot(h);
    cycle.base = cycleBase;
    cycle.end = cycleEnd;
    cycle.gripUntouched = cycle.gripLabels.every((l) => l === 'Grip — Clutch')
      && cycleEnd.grip === 'engage';
    cycle.othersUntouched = ['face_primary', 'face_secondary', 'thumbstick_y',
      'thumbstick_x'].every((k) => cycleEnd[k] === cycleBase[k]);
    cycle.twoClutchMiddle = (() => {
      const mid = (cycle.transitions[0] || {}).after || {};
      const holders = Object.keys(mid).filter((k) => mid[k] === 'engage');
      return holders.length === 2 && holders.indexOf('grip') !== -1
        && holders.indexOf('trigger') !== -1;
    })();
    result.snapshots.mx_trigger_cycle = cycle;
    if (!cycle.gripUntouched) {
      fail(result, 'mx_b: Grip changed during the Trigger cycle', cycle);
    }
    if (!cycle.othersUntouched) {
      fail(result, 'mx_b: a non-Trigger row changed during the Trigger cycle', cycle);
    }
    if (!cycle.twoClutchMiddle) {
      fail(result, 'mx_b: middle step is not the transient two-Clutch draft', cycle);
    }
    if (!((cycle.transitions || []).every((t) => t.onlyTappedChanged))) {
      fail(result, 'mx_b: Trigger cycle tap changed another row', cycle.transitions);
    }
    if (!(cycle.affords[0] && cycle.affords[0].disabled === true
        && typeof cycle.affords[0].status === 'string'
        && cycle.affords[0].status.indexOf('Clutch is assigned to multiple controls') !== -1)) {
      fail(result, 'mx_b: two-Clutch middle step is not red-blocked with Apply disabled',
        cycle.affords);
    }
    if (!(cycle.affords[1] && cycle.affords[1].disabled === false)) {
      fail(result, 'mx_b: post-cycle draft does not re-enable Apply', cycle.affords);
    }
    // Rebuild MX-B: digital faces + Trigger clutch, Grip cleared to None.
    await h.tapMappingRowUntil('face_primary', 'Gripper Close');
    await h.tapMappingRowUntil('face_secondary', 'Gripper Open');
    const homing = { transitions: [] };
    await moveClutchNonDestructive(h, result, homing, 'trigger');
    cycle.homing = homing.transitions;
    await h.tapMappingRowToLabel('Grip:', 'Grip: None');
    const draftB = await draftBindingsSnapshot(h);
    if (draftB.trigger !== 'engage' || draftB.grip !== 'none'
      || draftB.face_primary !== 'gripper_close' || draftB.face_secondary !== 'gripper_open'
      || draftB.thumbstick_x !== 'wrist_roll_analog') {
      fail(result, 'mx_b: draft is not the intended MX-B map before Apply', draftB);
    }
    const affordB = await assertDirtyValidApply(h, result, 'MX-B');
    s = await h.applyMapping('Custom');
    const eff = s.hands.right.effective || {};
    (result.snapshots.mx_maps || (result.snapshots.mx_maps = [])).push(
      { name: 'MX-B', clutch: 'trigger', effective: eff,
        fallback: !!s.hands.right.fallback, clutchNotice: null,
        preStatus: affordB.preStatus, preNotice: affordB.preNotice,
        applyEnabled: affordB.applyEnabled });
    if (eff.scheme !== 'Custom' || s.hands.right.fallback) {
      throw new Error('MX-B: map not Custom effective: ' + JSON.stringify(eff));
    }
  }
  await mxResetPose(h);
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mx_b clutch engage' });
    await h.settle({ minFrames: 3 });
    s = await h.readState();
    if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9) {
      fail(result, 'mx_b: clutch packet trigger not pinned', s.hands.right.resolved);
    }
    await mxMoveX(h);
    s = await h.readState();
    phaseSeq(result, 'mx_b_trigger_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
  }
  await mxDigitalPair(h, result,
    (v) => mxFace(h, 'secondary', v), 'mx_b_open_B',
    (v) => mxFace(h, 'primary', v), 'mx_b_close_A');
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === false,
      { desc: 'mx_b clutch release' });
    await sleep(300);
    s = await h.readState();
    if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9) {
      fail(result, 'mx_b: disengaged trigger not pinned at 0.5', s.hands.right.resolved);
    }
    phaseSeq(result, 'mx_b_release', w0, s.sequence,
      { enabled: false, trigger: 0.5, joystickX: 0, hold: true });
  }

  // C: NON-DESTRUCTIVE clutch walk Grip->Trigger->A/X->B/Y. Every single
  // tap is recorded with before/after bindings and must change ONLY the
  // tapped row (transient 0/2-Clutch drafts included) — the real-browser
  // regression for mappings being cleared.
  {
    await openMappingIfNeeded(h);
    const rec = { transitions: [] };
    await moveClutchNonDestructive(h, result, rec, 'grip');
    for (const target of ['trigger', 'face_primary', 'face_secondary']) {
      await moveClutchNonDestructive(h, result, rec, target);
    }
    result.snapshots.mx_clutch_walk = rec.transitions;
    if (!rec.transitions.length
      || !rec.transitions.every((t) => t.onlyTappedChanged)) {
      fail(result, 'mx_c: clutch walk tap changed a row it did not tap',
        rec.transitions);
    }
    const affordC = await assertDirtyValidApply(h, result, 'MX-C');
    s = await h.applyMapping('Custom');
    const eff = s.hands.right.effective || {};
    (result.snapshots.mx_maps || (result.snapshots.mx_maps = [])).push(
      { name: 'MX-C', clutch: 'face_secondary', effective: eff,
        fallback: !!s.hands.right.fallback, clutchNotice: null,
        preStatus: affordC.preStatus, preNotice: affordC.preNotice,
        applyEnabled: affordC.applyEnabled });
    if (eff.scheme !== 'Custom' || s.hands.right.fallback) {
      throw new Error('MX-C: map not Custom effective: ' + JSON.stringify(eff));
    }
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'secondary', true);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mx_c B engage' });
    await h.settle({ minFrames: 3 });
    await mxMoveX(h);
    s = await h.readState();
    phaseSeq(result, 'mx_c_engage_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'secondary', false);
    await sleep(300);
    s = await h.readState();
    if (s.hands.right.engaged) fail(result, 'mx_c: B release did not disengage', s.hands.right);
    phaseSeq(result, 'mx_c_release', w0, s.sequence,
      { enabled: false, trigger: 0.5, joystickX: 0, hold: true });
  }

  // D: Thumbstick U/D = Gripper Analog under a Grip clutch. Stick Y drives
  // the wire trigger (up -> 1.0 open, down -> 0.0 close), neutral at rest.
  await buildCustomMap(h, result, 'MX-D', 'grip', [
    ['trigger', 'None'],
    ['face_primary', 'None'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'Gripper Analog'],
    ['thumbstick_x', 'None'],
  ]);
  await mxResetPose(h);
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  s = await h.readState();
  if (!s.hands.right.engaged) fail(result, 'mx_d: grip did not engage', s.hands.right);
  {
    const w0 = s.sequence;
    await mxMoveX(h);
    s = await h.readState();
    phaseSeq(result, 'mx_d_grip_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  await sleep(350);
  {
    // Open-first: the gripper rests closed, so up/open first gives full
    // travel both ways. Raw WebXR Y: -1 is physically up.
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', 0, -1)`);
    await mxWaitResolvedTrigger(h, 1.0, 'mx_d_open_up synthesis');
    await sleep(450);
    s = await h.readState();
    phaseSeq(result, 'mx_d_open_up', w0, s.sequence,
      { enabled: true, trigger: 1.0, joystickX: 0 });
    await h.ev(`window.__teleop.stick('right', 0, 0)`);
    await sleep(200);
  }
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', 0, 1)`);
    await mxWaitResolvedTrigger(h, 0.0, 'mx_d_close_down synthesis');
    await sleep(450);
    s = await h.readState();
    phaseSeq(result, 'mx_d_close_down', w0, s.sequence,
      { enabled: true, trigger: 0.0, joystickX: 0 });
    await h.ev(`window.__teleop.stick('right', 0, 0)`);
    await sleep(200);
  }
  s = await h.readState();
  if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9) {
    fail(result, 'mx_d: stick rest is not neutral 0.5', s.hands.right.resolved);
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);
  s = await h.readState();
  if (s.hands.right.engaged) fail(result, 'mx_d: release did not disengage', s.hands.right);

  // E: Thumbstick L/R = Wrist Roll Analog under a Grip clutch.
  await buildCustomMap(h, result, 'MX-E', 'grip', [
    ['trigger', 'None'],
    ['face_primary', 'None'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'Wrist Roll Analog'],
  ]);
  await mxResetPose(h);
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  s = await h.readState();
  if (!s.hands.right.engaged) fail(result, 'mx_e: grip did not engage', s.hands.right);
  {
    const w0 = s.sequence;
    await mxMoveX(h);
    s = await h.readState();
    if (!s.hands.right.engaged) fail(result, 'mx_e: enabled hold failed', s.hands.right);
    phaseSeq(result, 'mx_e_grip_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  for (const [x, name, joy] of [
    [-1.0, 'mx_e_roll_left', -1.0],
    [1.0, 'mx_e_roll_right', 1.0],
  ]) {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', ${x}, 0)`);
    await h.waitFor(async () => {
      const q = await h.readState();
      return Math.abs(q.hands.right.resolved.joystickX - joy) < 1e-9;
    }, { desc: name + ' roll synthesis' });
    await sleep(650);
    s = await h.readState();
    if (!s.hands.right.engaged) fail(result, name + ': disengaged mid-roll', s.hands.right);
    phaseSeq(result, name, w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: joy });
    await h.ev(`window.__teleop.stick('right', 0, 0)`);
    await sleep(200);
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);
  s = await h.readState();
  if (s.hands.right.engaged) fail(result, 'mx_e: release did not disengage', s.hands.right);

  // F: Grip=Clutch no-leakage sweep (applied map is still MX-E: grip
  // holds engage, NO input holds gripper_analog). The probe is OFF by
  // default in production: first prove silence (no grip-probe console
  // emission while disabled), then opt in at runtime via
  // window.__telerobotGripProbeEnabled and vary the button[1] squeeze
  // value 0.0..1.0 via the value-only setter (pressed stays held so the
  // engage hold is genuine throughout) and prove the wire trigger never
  // follows: it stays pinned at the 0.5 neutral the whole sweep. The
  // grip-probe min/max spread proves the physical sweep really happened
  // (readState exposes no analog readout). Then pin the grip row's FULL
  // action cycle: exactly None / Clutch / Gripper Analog — Gripper
  // Open/Close must never appear — with no `Clutch Input:` selector
  // anywhere; discard the cycle walk via Back (zero backend traffic).
  {
    const silenceTexts = await h.ev(
      `(() => { try { return (window.__teleop.collectConsoleErrors() || [])` +
      `.map((e) => String((e && e.message) || (e && e.text) || '')); } catch (e) { return []; } })()`);
    const silenceHits = (silenceTexts || []).filter((t) => t.indexOf('grip-probe') !== -1);
    result.snapshots.mx_probe_silence = { hits: silenceHits };
    if (silenceHits.length !== 0) {
      fail(result, 'mx_f: grip probe emitted while disabled (production must be silent)',
        silenceHits);
    }
    await h.ev('window.__telerobotGripProbeEnabled = true');
    await mxResetPose(h);
    await h.ev(`window.__teleop.grip('right', true)`);
    await h.settle({ minFrames: 3 });
    let fs = await h.readState();
    if (!fs.hands.right.engaged) fail(result, 'mx_f: grip did not engage', fs.hands.right);
    const probeBefore = await h.ev('window.__teleop.gripProbe()');
    const clutchSweep = [];
    const F_VALUES = [0.0, 0.25, 0.5, 0.75, 1.0];
    for (let i = 0; i < F_VALUES.length; i++) {
      const value = F_VALUES[i];
      const w0 = (await h.readState()).sequence;
      await h.ev(`window.__teleop.setGripAnalog('right', ${value})`);
      await h.waitFor(async () => {
        const q = await h.readState();
        return Math.abs(q.hands.right.resolved.trigger - 0.5) < 1e-9;
      }, { desc: `mx_f neutral at grip ${value}` });
      await sleep(400);
      const q = await h.readState();
      clutchSweep.push({ value, wire: q.hands.right.resolved.trigger,
        engaged: q.hands.right.engaged, seqStart: w0, seqEnd: q.sequence });
      if (!q.hands.right.engaged) {
        fail(result, `mx_f: disengaged mid-sweep at grip ${value}`, q.hands.right);
      }
      if (Math.abs(q.hands.right.resolved.trigger - 0.5) > 1e-9) {
        fail(result, `mx_f: wire trigger leaked grip analog ${value}`,
          q.hands.right.resolved);
      }
      phaseSeq(result, `mx_f_sweep_${i}`, w0, q.sequence,
        { enabled: true, trigger: 0.5, joystickX: 0 });
    }
    const probeAfter = await h.ev('window.__teleop.gripProbe()');
    result.snapshots.mx_clutch_sweep = { values: clutchSweep,
      probeBefore: probeBefore && probeBefore.right,
      probeAfter: probeAfter && probeAfter.right };
    await h.ev(`window.__teleop.grip('right', false)`);
    await sleep(300);
  }

  // F-cycle: grip offers exactly None / Clutch / Gripper Analog.
  // Pin the grip row's full action cycle, then discard via Back.
  {
    await openMappingIfNeeded(h);
    const seen = [];
    const startLabel = await h.ev(`window.__teleop.mappingRowLabel('Grip:')`);
    for (let i = 0; i < 6; i++) {
      const label = await h.ev(`window.__teleop.mappingRowLabel('Grip:')`);
      if (seen.indexOf(label) !== -1) break;
      seen.push(label);
      await h.tapMappingRow('Grip:', 1);
    }
    const editorTexts = ((await h.ev('window.__teleop.editorRows()')).visible || [])
      .map((t) => String(t));
    result.snapshots.mx_grip_cycle = { startLabel, cycle: seen,
      hasGripperAnalog: seen.some((t) => t.indexOf('Gripper Analog') !== -1),
      hasOpenClose: seen.some((t) => t.indexOf('Gripper Open') !== -1
        || t.indexOf('Gripper Close') !== -1),
      selectorAbsent: !editorTexts.some((t) => t.indexOf('Clutch Input:') !== -1) };
    if (!result.snapshots.mx_grip_cycle.hasGripperAnalog) {
      fail(result, 'mx_f: grip row does not offer Gripper Analog', seen);
    }
    if (result.snapshots.mx_grip_cycle.hasOpenClose) {
      fail(result, 'mx_f: grip row offers Gripper Open/Close', seen);
    }
    if (seen.length !== 3) {
      fail(result, 'mx_f: grip row cycle is not exactly None/Clutch/Gripper Analog', seen);
    }
    if (!result.snapshots.mx_grip_cycle.selectorAbsent) {
      fail(result, 'mx_f: Clutch Input selector still present', editorTexts);
    }
    const ackF0 = await h.ev('window.__teleop.ackCount()');
    const stF0 = await h.ev('window.__teleop.stateCount()');
    await h.backFromMapping();
    const ackF1 = await h.ev('window.__teleop.ackCount()');
    const stF1 = await h.ev('window.__teleop.stateCount()');
    if (ackF1 !== ackF0 || stF1 !== stF0) {
      fail(result, 'mx_f: cycle walk + Back reached the backend',
        { ackF0, ackF1, stF0, stF1 });
    }
  }

  // G (regression b: two Clutches block; zero Clutch blocks): the applied
  // map is MX-E (Grip=Clutch). Open the editor: cycle Grip away once
  // (Clutch -> Gripper Analog) -> zero-Clutch draft asks 'Choose one
  // Clutch before applying' (red block, Apply disabled, zero sends).
  // Repair Grip back to Clutch, pin Trigger to None, then tap Trigger once
  // -> Grip + Trigger both hold Clutch -> red 'Clutch is assigned to
  // multiple controls' block with Apply disabled and zero sends. Cycle
  // Trigger away once -> valid immediately with Grip still Clutch. Apply
  // once as MX-G (Grip clutch + Trigger analog), then drive the grip
  // engage (wire stays at the neutral physical trigger).
  {
    await openMappingIfNeeded(h);
    const holderNow = await h.mappingHolderInput();
    if (holderNow !== 'grip') {
      fail(result, 'mx_g: expected the Grip holder from MX-E', { holder: holderNow });
    }
    const walkG = { transitions: [] };
    await tapRowNonDestructive(h, result, walkG, 'grip');
    await sleep(450);
    const zeroProbe = await tryApplyExpectBlocked(h);
    result.snapshots.mx_zero_probe = zeroProbe;
    if (!(zeroProbe.acksSame === true
        && zeroProbe.statesSame === true && zeroProbe.stillOpen === true
        && zeroProbe.applyDisabled === true
        && typeof zeroProbe.status === 'string'
        && zeroProbe.status.indexOf('Choose one Clutch before applying') !== -1)) {
      fail(result, 'mx_g: zero-Clutch draft did not block Apply with the choose-one line',
        zeroProbe);
    }
    // Repair: Grip back to Clutch (analog -> none -> engage).
    await h.tapMappingRowUntil('grip', 'Clutch');
    await h.tapMappingRowToLabel('Trigger:', 'Trigger: None');
    // Two Clutches: one Trigger tap (None -> Clutch); Grip untouched.
    await tapRowNonDestructive(h, result, walkG, 'trigger');
    await sleep(450);
    const twoDraft = await draftBindingsSnapshot(h);
    result.snapshots.mx_two_clutch = { draft: twoDraft,
      transitions: walkG.transitions };
    if (twoDraft.grip !== 'engage' || twoDraft.trigger !== 'engage') {
      fail(result, 'mx_g: Trigger tap did not create Grip+Trigger two-Clutch draft',
        twoDraft);
    }
    const twoProbe = await tryApplyExpectBlocked(h);
    result.snapshots.mx_two_probe = twoProbe;
    if (!(twoProbe.acksSame === true
        && twoProbe.statesSame === true && twoProbe.stillOpen === true
        && twoProbe.applyDisabled === true
        && typeof twoProbe.status === 'string'
        && twoProbe.status.indexOf('Clutch is assigned to multiple controls') !== -1)) {
      fail(result, 'mx_g: two-Clutch draft did not red-block with Apply disabled',
        twoProbe);
    }
    // Cycle Trigger away once (Clutch -> Gripper Analog): valid
    // immediately, Grip still Clutch.
    await tapRowNonDestructive(h, result, walkG, 'trigger');
    await sleep(450);
    const repairedDraft = await draftBindingsSnapshot(h);
    const repairedAfford = await mappingApplyAffordance(h);
    result.snapshots.mx_two_repaired = { draft: repairedDraft, afford: repairedAfford };
    if (repairedDraft.grip !== 'engage' || repairedDraft.trigger === 'engage') {
      fail(result, 'mx_g: cycling Trigger away did not leave Grip as the only Clutch',
        repairedDraft);
    }
    if ((await h.readState()).panel.mappingStatus !== 'Unsaved changes — Apply to save'
      || !repairedAfford || repairedAfford.disabled !== false) {
      fail(result, 'mx_g: repaired draft is not dirty-valid with Apply enabled',
        { status: (await h.readState()).panel.mappingStatus, afford: repairedAfford });
    }
    if (!(walkG.transitions.every((t) => t.onlyTappedChanged))) {
      fail(result, 'mx_g: a repair tap changed a row it did not tap',
        walkG.transitions);
    }
    const affordG = await assertDirtyValidApply(h, result, 'MX-G');
    const ackG0 = await h.ev('window.__teleop.ackCount()');
    s = await h.applyMapping('Custom');
    const ackG1 = await h.ev('window.__teleop.ackCount()');
    if (ackG1 !== ackG0 + 1) {
      fail(result, 'mx_g: repair Apply did not produce exactly one apply',
        { ackG0, ackG1 });
    }
    const eff = s.hands.right.effective || {};
    (result.snapshots.mx_maps || (result.snapshots.mx_maps = [])).push(
      { name: 'MX-G', clutch: 'grip', effective: eff,
        fallback: !!s.hands.right.fallback, clutchNotice: null,
        preStatus: affordG.preStatus, preNotice: affordG.preNotice,
        applyEnabled: affordG.applyEnabled });
    if (eff.scheme !== 'Custom' || (eff.bindings || {}).grip !== 'engage'
        || (eff.bindings || {}).trigger !== 'gripper_analog'
        || s.hands.right.fallback) {
      throw new Error('MX-G: repaired map not Custom effective: ' + JSON.stringify(eff));
    }
  }
  // MX-G holds Trigger=Gripper Analog: the squeeze source is the physical
  // trigger, parked at the 0.5 neutral first, and the grip button (clutch)
  // engages via the event path. The move proves clutch pinning (wire stays
  // 0.5), not analog leftovers.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.5, grip: false, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  {
    await h.ev(`window.__teleop.grip('right', true)`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mx_g clutch engage' });
    await h.settle({ minFrames: 3 });
    const w0 = (await h.readState()).sequence;
    await mxMoveX(h);
    s = await h.readState();
    if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9) {
      fail(result, 'mx_g: wire trigger not pinned at neutral', s.hands.right.resolved);
    }
    phaseSeq(result, 'mx_g_grip_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);

  // J (mixed analog+button wrist roll is a WARNING, not a block): from MX-G
  // (Grip clutch + Trigger analog), map A/X to Wrist Roll Right while L/R
  // holds Wrist Roll Analog. The amber 'Warning: Wrist Roll has both analog
  // and button controls' notice appears, Apply stays enabled, and Apply
  // succeeds as MX-J. A grip-engage drive proves the map effective.
  await buildCustomMap(h, result, 'MX-J', 'grip', [
    ['trigger', 'None'],
    ['face_primary', 'Wrist Roll Right'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'Wrist Roll Analog'],
  ]);
  {
    const recJ = (result.snapshots.mx_maps || []).filter((m) => m.name === 'MX-J')[0] || {};
    if (!(typeof recJ.preNotice === 'string'
        && recJ.preNotice.indexOf('Warning: Wrist Roll has both analog and button controls') !== -1)) {
      fail(result, 'mx_j: mixed wrist draft shows no analog+button warning', recJ);
    }
    if (recJ.applyEnabled !== true) {
      fail(result, 'mx_j: Apply not enabled on the mixed-wrist warning draft', recJ);
    }
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.5, grip: false, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  {
    await h.ev(`window.__teleop.grip('right', true)`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mx_j grip engage' });
    await h.settle({ minFrames: 3 });
    const w0 = (await h.readState()).sequence;
    await mxMoveX(h);
    s = await h.readState();
    phaseSeq(result, 'mx_j_engage_move', w0, s.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  {
    // Sustained-hold window past the release edge: the 1-2 in-flight
    // frames between the grip event and the disengaged packet are a
    // load-dependent edge transient (not hold evidence), so the window
    // starts once disengagement is observed and proves the hold after it.
    await h.ev(`window.__teleop.grip('right', false)`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === false,
      { desc: 'mx_j grip release' });
    await sleep(300);
    const w0 = (await h.readState()).sequence;
    await sleep(300);
    s = await h.readState();
    if (s.hands.right.engaged) fail(result, 'mx_j: grip re-engaged during hold', s.hands.right);
    phaseSeq(result, 'mx_j_release', w0, s.sequence,
      { enabled: false, trigger: 0.5, joystickX: 0, hold: true });
  }

  // H (regression c: duplicate non-Clutch is a WARNING, not a block):
  // Trigger=Clutch + Grip=Gripper Analog + Thumbstick L/R=Gripper Analog.
  // The amber 'Warning: Gripper Analog is mapped to multiple controls'
  // notice appears, Apply stays enabled, and Apply succeeds as MX-H.
  // Engage via the trigger, then drive the grip squeeze
  // 0.0/0.25/0.5/0.75/1.0 (+ 2.5 malformed -> neutral 0.5) through fake
  // button[1]; per-action analog arbitration (last meaningful mover wins,
  // eps 0.01) keeps the resting L/R stick out of the way, so the wire
  // trigger follows the sanitized grip value per frame (server JSONL
  // proves it via the per-value phase windows below).
  await buildCustomMap(h, result, 'MX-H', 'trigger', [
    ['grip', 'Gripper Analog'],
    ['face_primary', 'None'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'Gripper Analog'],
  ]);
  {
    const recH = (result.snapshots.mx_maps || []).filter((m) => m.name === 'MX-H')[0] || {};
    if (!(typeof recH.preNotice === 'string'
        && recH.preNotice.indexOf('Warning: Gripper Analog is mapped to multiple controls') !== -1)) {
      fail(result, 'mx_h: duplicate-analog draft shows no multiple-controls warning', recH);
    }
    if (recH.applyEnabled !== true) {
      fail(result, 'mx_h: Apply not enabled on the duplicate-analog warning draft', recH);
    }
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0, grip: 0.0, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  {
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mx_h clutch engage' });
    await h.settle({ minFrames: 3 });
    // Arbitration ownership preamble: MX-H holds TWO gripper_analog
    // sources (grip + resting L/R stick), so the wire follows the last
    // meaningful mover (eps 0.01) from neutral baselines — driving the
    // baseline value itself is not a move and would read neutral. Drive a
    // throwaway endpoint first (grip -> 1.0 takes ownership), then run the
    // recorded series from 0.0 (unrecorded: ownership setup, not evidence).
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 1.0 })})`);
    await mxWaitResolvedTrigger(h, 1.0, 'mx_h ownership preamble');
    await sleep(400);
    const E_VALUES = [0.0, 0.25, 0.5, 0.75, 1.0, 2.5];
    const gripSeries = [];
    for (let i = 0; i < E_VALUES.length; i++) {
      const value = E_VALUES[i];
      const expected = value > 1 ? 0.5 : value;
      await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: value })})`);
      await mxWaitResolvedTrigger(h, expected, `mx_h grip ${value} synthesis`);
      // Steady-state window: the evidence window must start AFTER the
      // server frames catch up to the synthesis. Starting it at the drive
      // leaves pre-synthesis frames (previous step's value) inside windows
      // narrower than the suite's time trim — a latency artifact, not wire
      // evidence. The transition itself is proven by the wait above.
      await sleep(150);
      const w0 = (await h.readState()).sequence;
      await sleep(400);
      const q = await h.readState();
      gripSeries.push({ value, wire: q.hands.right.resolved.trigger,
        seqStart: w0, seqEnd: q.sequence });
      if (!q.hands.right.engaged) {
        fail(result, `mx_h: disengaged mid-sweep at grip ${value}`, q.hands.right);
      }
      if (Math.abs(q.hands.right.resolved.trigger - expected) > 1e-9) {
        fail(result, `mx_h: wire ${q.hands.right.resolved.trigger} != driven grip ${value}`,
          q.hands.right.resolved);
      }
      phaseSeq(result, `mx_h_grip_${i}`, w0, q.sequence,
        { enabled: true, trigger: expected, joystickX: 0 });
    }
    result.snapshots.mx_grip_series = gripSeries;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0, grip: 0.0 })})`);
    await sleep(300);
  }

  // I: reference semantics — Trigger=Gripper Analog under a grip clutch
  // (MX-I), driven with the same values. The suite asserts the H and I
  // wire series match exactly (same sanitizer band, same default Trigger
  // Direction mode); per-value phase windows prove the server-side wire.
  await buildCustomMap(h, result, 'MX-I', 'grip', [
    ['trigger', 'Gripper Analog'],
    ['face_primary', 'None'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'None'],
  ]);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0, grip: false, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  {
    await h.ev(`window.__teleop.grip('right', true)`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mx_i grip engage' });
    await h.settle({ minFrames: 3 });
    const E_VALUES = [0.0, 0.25, 0.5, 0.75, 1.0, 2.5];
    const trigSeries = [];
    for (let i = 0; i < E_VALUES.length; i++) {
      const value = E_VALUES[i];
      const expected = value > 1 ? 0.5 : value;
      await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: value })})`);
      await mxWaitResolvedTrigger(h, expected, `mx_i trigger ${value} synthesis`);
      // Steady-state window (same latency rationale as the MX-H sweep):
      // the evidence window starts after the server frames catch up.
      await sleep(150);
      const w0 = (await h.readState()).sequence;
      await sleep(400);
      const q = await h.readState();
      trigSeries.push({ value, wire: q.hands.right.resolved.trigger,
        seqStart: w0, seqEnd: q.sequence });
      if (!q.hands.right.engaged) {
        fail(result, `mx_i: disengaged mid-sweep at trigger ${value}`, q.hands.right);
      }
      if (Math.abs(q.hands.right.resolved.trigger - expected) > 1e-9) {
        fail(result, `mx_i: wire ${q.hands.right.resolved.trigger} != driven trigger ${value}`,
          q.hands.right.resolved);
      }
      phaseSeq(result, `mx_i_trig_${i}`, w0, q.sequence,
        { enabled: true, trigger: expected, joystickX: 0 });
    }
    result.snapshots.mx_trig_series = trigSeries;
    await h.ev(`window.__teleop.grip('right', false)`);
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
    await sleep(300);
  }

  // J: draft-editing hygiene — the tap batches above already fail on any
  // backend traffic mid-edit; close the walk by proving the run's ack delta
  // is exactly the 9 Applies (MX-A/B/C/D/E/G/J/H/I) and no console/page
  // error mentions invalid bindings (the suite proves the backend JSONL
  // side).
  {
    const acksAfter = await h.ev('window.__teleop.ackCount()');
    const statesAfter = await h.ev('window.__teleop.stateCount()');
    const consoleTexts = await h.ev(
      `(() => { try { return (window.__teleop.collectConsoleErrors() || [])` +
      `.map((e) => String((e && e.message) || '')); } catch (e) { return []; } })()`);
    const hits = (consoleTexts || []).filter((t) => t.indexOf('invalid control bindings') !== -1);
    mxWalk.acksAfter = acksAfter;
    mxWalk.statesAfter = statesAfter;
    mxWalk.applyDelta = acksAfter - mxWalk.acksBefore;
    mxWalk.consoleInvalidBindingHits = hits;
    if (mxWalk.applyDelta !== 9) {
      fail(result, 'mx_j: ack delta is not exactly the 9 Applies', mxWalk);
    }
    if (hits.length !== 0) {
      fail(result, 'mx_j: console mentions invalid control bindings', hits);
    }
  }
}

async function scen_browser_clutch_stress(h, result, opts) {
  // Resolver-state stress for the Part A controller-axes gate change: bounded
  // engage/release cycling under Alternative (grip clutch, UI-exempt) and one
  // Custom trigger clutch, interleaved with GENUINELY ACTIVE UI holds
  // (uiHoldStart keeps the manager interaction live for ~600ms while clutch
  // presses stream on the real path). The backend soak cannot exercise this
  // gate; these windows can. Every intended engage is counted page-side; the
  // suite asserts 100% plus server-side enabled/motion on sampled windows,
  // zero motion during genuine suppression, and post-release lease drain.
  await h.ensureConnected();
  const stress = {
    alt: { attempted: 0, engaged: 0, released: 0 },
    custom: { attempted: 0, engaged: 0, released: 0 },
    suppressed: { attempted: 0, suppressed: 0 },
    postdrain: { attempted: 0, ok: 0 },
  };
  result.snapshots.stress = stress;
  // Hold rows: ALWAYS enabled + visible on the Control tab in every
  // scheme/mapping. Smooth/Scale/Natural Arc/Joint never disable or hide
  // (Trigger disables without gripper_analog; Grip Speed hides with no
  // gripper motion; scheme/nav freeze during mapping sends).
  // Cancel-releases never fire, so labels stay stable
  // across all hold cycles.
  const rows = ['Smooth: Balanced', 'Workspace Scale: 1:1', 'Natural Arc: Off', 'Joint: High'];
  let rowAt = 0;
  const ALT_N = 60;
  const CUSTOM_N = 60;

  async function uiHoldCycle(label) {
    // Genuine suppression window: hold the UI press ~600ms with trigger
    // events streaming on the real path; returns [hold, w0, w1] seq bounds.
    const w0 = (await h.readState()).sequence;
    const hold = await h.ev(
      `window.__teleop.uiHoldStart(${JSON.stringify(label)}, {})`, true);
    if (!hold || !hold.ok || hold.uiActive !== true) {
      // Defensive cancel-release after every failed start: uiHoldStart
      // latches only genuine interactions (so normally there is nothing to
      // release), but skipping release here is what cascaded 'a UI hold is
      // already active' across all later windows.
      try { await h.ev(`window.__teleop.uiHoldEnd({cancel: true})`, true); } catch (e) {}
      const fails = result.snapshots.stressHoldFails
        || (result.snapshots.stressHoldFails = []);
      fails.push({ label, hold });
      fail(result, 'stress: UI hold not genuinely active', hold);
      return null;
    }
    await sleep(150);
    await h.ev(`window.__teleop.uiHoldStream(0.7)`);
    await sleep(450);
    const w1 = (await h.readState()).sequence;
    return [hold, w0, w1];
  }

  async function uiHoldRelease() {
    // Cancel-release: ends the genuinely-active interaction with no
    // button-action, so hold rows never cycle their settings (labels stay
    // stable for the next hold) and no unrelated applies are sent.
    const end = await h.ev(`window.__teleop.uiHoldEnd({cancel: true})`, true);
    if (!end || !end.ok) fail(result, 'stress: UI hold release failed', end);
    if (end && end.uiActive) {
      fail(result, 'stress: UI interaction still active after cancel release', end);
    }
    await sleep(450);
    return end;
  }

  // Part 1: Alternative grip clutch (UI-exempt by contract).
  await h.setScheme('Alternative');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.5, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 5 });
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  {
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'stress: alt first engage failed', q.hands.right);
    const w0 = q.sequence;
    await mxMoveX(h);
    const q2 = await h.readState();
    phaseSeq(result, 'st_alt_first', w0, q2.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(150);
  let exemptWindows = 0;
  for (let i = 0; i < ALT_N; i++) {
    stress.alt.attempted += 1;
    await h.ev(`window.__teleop.grip('right', true)`);
    await sleep(120);
    let q = await h.readState();
    if (q.hands.right.engaged) stress.alt.engaged += 1;
    else fail(result, `stress: alt cycle ${i} did not engage`, q.hands.right);
    await h.ev(`window.__teleop.grip('right', false)`);
    await sleep(120);
    q = await h.readState();
    if (!q.hands.right.engaged) stress.alt.released += 1;
    else fail(result, `stress: alt cycle ${i} did not release`, q.hands.right);
    if (i % 15 === 14) {
      // Exempt proof under a genuinely active UI hold: grip stays engaged
      // and the arm moves while the manager interaction is live. The window
      // starts AFTER the fresh engage (the hold onset + disengaged prefix
      // carry enabled:false by construction).
      const win = await uiHoldCycle(rows[(rowAt++) % rows.length]);
      if (!win) continue;
      await h.ev(`window.__teleop.grip('right', true)`);
      await h.settle({ minFrames: 2 });
      let u = await h.readState();
      if (!u.hands.right.engaged) {
        fail(result, `stress: alt exempt engage failed at cycle ${i}`, u.hands.right);
      }
      const w0 = u.sequence;
      await mxMoveX(h, 6);
      u = await h.readState();
      phaseSeq(result, `st_alt_exempt_${exemptWindows}`, w0, u.sequence,
        { enabled: true, trigger: 0.5, joystickX: 0, moved: true });
      exemptWindows += 1;
      await h.ev(`window.__teleop.grip('right', false)`);
      await sleep(150);
      await uiHoldRelease();
    }
  }

  // Part 2: one Custom trigger clutch with genuine suppression windows.
  await h.setScheme('Custom');
  await buildCustomMapStress(h, result, 'trigger');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0, primary: false, secondary: false, grip: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'stress custom first engage' });
    await h.settle({ minFrames: 3 });
    await mxMoveX(h);
    const q = await h.readState();
    phaseSeq(result, 'st_custom_first', w0, q.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await sleep(150);
  let supWindows = 0;
  for (let i = 0; i < CUSTOM_N; i++) {
    if (i % 12 === 5) {
      // Genuine suppression: the UI press IS the trigger clutch input, so
      // the held 0.7 doubles as the engage attempt; it must NOT engage while
      // the interaction is live, and the lease must drain after release so
      // the very next engage works.
      stress.suppressed.attempted += 1;
      const win = await uiHoldCycle(rows[(rowAt++) % rows.length]);
      if (!win) continue;
      const [, w0, w1] = win;
      const q = await h.readState();
      if (!q.hands.right.engaged) stress.suppressed.suppressed += 1;
      else fail(result, `stress: custom cycle ${i} engaged during UI hold`, q.hands.right);
      phaseSeq(result, `st_custom_suppressed_${supWindows}`, w0, w1,
        { enabled: false, trigger: 0.5, hold: true });
      supWindows += 1;
      await uiHoldRelease();
      await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
      await h.waitFor(async () => {
        const u = await h.readState();
        return u.uiButtons === 0 && u.uiGrabs === 0;
      }, { desc: 'stress lease drain', timeout: 8000 });
      await sleep(150);
      stress.postdrain.attempted += 1;
      await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
      await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
        { desc: 'stress post-drain engage', timeout: 8000 });
      const u = await h.readState();
      if (u.hands.right.engaged) stress.postdrain.ok += 1;
      else fail(result, `stress: post-drain engage failed at cycle ${i}`, u.hands.right);
      if (stress.postdrain.attempted === 1) {
        const g0 = u.sequence;
        await mxMoveX(h, 6);
        const u2 = await h.readState();
        phaseSeq(result, 'st_custom_postdrain', g0, u2.sequence,
          { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
      }
      await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
      await sleep(150);
      continue;
    }
    stress.custom.attempted += 1;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
    await sleep(120);
    let q = await h.readState();
    if (q.hands.right.engaged) stress.custom.engaged += 1;
    else fail(result, `stress: custom cycle ${i} did not engage`, q.hands.right);
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
    await sleep(120);
    q = await h.readState();
    if (!q.hands.right.engaged) stress.custom.released += 1;
    else fail(result, `stress: custom cycle ${i} did not release`, q.hands.right);
  }
  async function buildCustomMapStress(hh, rr, clutch) {
    // Local alias: the matrix builder throws on failure, which is what the
    // stress run wants too; snapshots land in mx_maps for the suite's
    // no-fallback proof. Row-based NON-DESTRUCTIVE: non-clutch rows first
    // (their cycle passes through engage — a transient two-Clutch draft),
    // the clutch row homed LAST, then the stale Grip holder cycled away to
    // None (no row clears itself).
    await openMappingIfNeeded(hh);
    await hh.tapMappingRowUntil('face_primary', 'Gripper Close');
    await hh.tapMappingRowUntil('face_secondary', 'Gripper Open');
    await hh.tapMappingRowUntil(clutch, 'Clutch');
    await hh.tapMappingRowToLabel('Grip:', 'Grip: None');
    const st = await hh.applyMapping('Custom');
    const eff = st.hands.right.effective || {};
    const maps = rr.snapshots.mx_maps || (rr.snapshots.mx_maps = []);
    maps.push({ name: 'STRESS-TRIG', clutch, effective: eff, fallback: !!st.hands.right.fallback });
    if (eff.scheme !== 'Custom' || (eff.bindings || {}).trigger !== 'engage') {
      throw new Error('stress clutch map not effective: ' + JSON.stringify(eff));
    }
    if (st.hands.right.fallback) throw new Error('stress clutch map in fallback');
    return st;
  }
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

  // Step 14: Trigger-as-Clutch Custom map through the real Controller
  // Mapping nav + editor.
  let clutchOk = false;
  let clutchDetail = null;
  try {
    await ensureCustomClutch(h, result);
    clutchOk = true;
  } catch (e) {
    clutchDetail = e && e.message;
  }
  s = await h.readState();
  smokeStep(result, 14, 'Trigger-as-Clutch Custom map via Controller Mapping nav',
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

// Permanent visual inspection scenario.  Every image is captured from the
// real production page after the same DOM/ray/trigger paths used by the
// functional browser scenarios; only XR hardware inputs are synthetic.
//
// 6-row row-based Clutch layout (no `Clutch Input:` selector): the editor
// shows exactly 6 rows (Grip / Trigger / A / X / B / Y / Thumbstick Up /
// Down / Thumbstick Left / Right); Clutch is a row action on eligible rows
// with a `<base> — Clutch` holder suffix; axes offer None/Gripper
// Analog/Wrist Roll Analog. Every mapping state below pins the 6-row
// inventory, selector absence, and the single-holder invariant page-side
// (pinVisualMappingState); the suite re-asserts holder suffix/row,
// inventory, and draft values from the manifest entries.
async function pinVisualMappingState(h, result, name, expect) {
  // Visual draft pin: 6 labeled rows, no 'Clutch Input:' selector, no old
  // direction rows, the expected Clutch-holder count (1 normally, 2 for the
  // red two-Clutch block), and the expected warning substrings in the amber
  // notice line. Also pins the layout audit (title/colors/Apply seat) and
  // the Apply affordance for the suite's style/seating assertions.
  expect = expect || {};
  const wantEngages = expect.engages === undefined ? 1 : expect.engages;
  const wantWarnings = expect.warnings || [];
  const inv = await h.mappingEditorInventory();
  const st = await h.readState();
  const labels = (inv.labels || []).map((t) => String(t));
  const selectorAbsent = !labels.some((t) => t.indexOf('Clutch Input:') !== -1);
  const oldDirectionLabels = labels.filter((t) =>
    t === 'Thumbstick Up:' || t === 'Thumbstick Down:'
    || t === 'Thumbstick Left:' || t === 'Thumbstick Right:'
    || t.indexOf('Thumbstick Horizontal') === 0);
  const holderLabels = labels.filter((t) => t.indexOf('— Clutch') !== -1);
  const holder = await h.mappingHolderInput();
  const draft = (st.panel && st.panel.draft) || {};
  const engages = Object.keys(draft.bindings || {})
    .filter((k) => draft.bindings[k] === 'engage');
  // Only the FIRST engage holder in input order carries the '— Clutch'
  // suffix; any further holder renders '<base>: Clutch'. The suffix count
  // is therefore exactly one whenever at least one Clutch exists; the
  // draft engage list carries the true holder count.
  const holdersOk = holderLabels.length === (wantEngages >= 1 ? 1 : 0)
    && engages.length === wantEngages
    && (wantEngages !== 1 || engages[0] === holder);
  const notice = (st.panel && st.panel.mappingNotice) || null;
  const status = (st.panel && st.panel.mappingStatus) || null;
  const warningsOk = wantWarnings.every((w) =>
    typeof notice === 'string' && notice.indexOf(w) !== -1);
  const layout = await h.ev('window.__teleop.layoutAudit()');
  const afford = await h.ev('window.__teleop.mappingApplyState()');
  const rec = { holder, engages, rows: inv.rows, labels, selectorAbsent,
    oldDirectionLabels, holderLabels, holdersOk,
    draft: draft.bindings || null,
    status, notice, warningsOk,
    layout, afford };
  result.snapshots.visualStates = result.snapshots.visualStates || {};
  result.snapshots.visualStates[name] = rec;
  if (!inv.open || (inv.rows || []).length !== 6
    || (inv.rows || []).some((r) => !r.label)) {
    fail(result, `visual ${name}: editor is not exactly 6 labeled rows`, inv);
  }
  if (!selectorAbsent) {
    fail(result, `visual ${name}: 'Clutch Input:' selector still present`, labels);
  }
  if (oldDirectionLabels.length !== 0) {
    fail(result, `visual ${name}: old thumbstick-direction rows still present`,
      oldDirectionLabels);
  }
  if (!holdersOk) {
    fail(result, `visual ${name}: editor does not show exactly ${wantEngages} Clutch holder(s)`,
      { holderLabels, engages, holder });
  }
  if (!warningsOk) {
    fail(result, `visual ${name}: amber notice misses an expected warning`,
      { notice, wantWarnings });
  }
  return rec;
}

async function scen_b7_visual(h, result, opts) {
  // Required visual states:
  //   (A) main Controls without 'Teleoperation';
  //   (B) 'Custom Controller Mapping' page: tab/title spacing, six rows,
  //       valid dirty draft, concise unsaved status, Apply enabled;
  //   (C) two Clutches: red block + Apply visibly disabled;
  //   (D) duplicate Gripper Analog: amber warning + Apply enabled;
  //   (E) mixed digital+analog wrist roll: amber warning + Apply enabled;
  //   (F) Arc ON: no retired wrist-compensation row; Natural Arc reads On.
  await h.ensureConnected();
  await h.setScheme('Standard');
  // (A) main Controls page: the removed Quest 'Teleoperation' title must be
  // absent scene-wide; the nav row reads 'Custom Controller Mapping  >'.
  await h.captureVisual('controls-standard', {
    state: 'Controls / Standard', description: 'Control tab, no Teleoperation title',
  });
  const navAudit = await h.ev('window.__teleop.navAudit()');
  result.snapshots.visualNavAudit = navAudit;
  if (!navAudit || navAudit.navCount !== 1) {
    fail(result, 'visual: Custom Controller Mapping nav is not unique', navAudit);
  }
  if ((navAudit.editMappingHits || []).length !== 0) {
    fail(result, "visual: 'Edit Mapping' text still present", navAudit);
  }
  if ((navAudit.teleopHits || []).length !== 0) {
    fail(result, "visual: 'Teleoperation' text still present", navAudit);
  }

  // (B) mapping page with a deterministic valid dirty draft: Grip clutch,
  // everything else None except U/D = Gripper Analog (no warnings).
  await h.setScheme('Custom');
  await openMappingIfNeeded(h);
  await h.tapMappingRowUntil('grip', 'Clutch');
  await h.tapMappingRowToLabel('Trigger:', 'Trigger: None');
  await h.tapMappingRowToLabel('A / X:', 'A / X: None');
  await h.tapMappingRowToLabel('B / Y:', 'B / Y: None');
  await h.tapMappingRowToLabel('Thumbstick Left / Right:', 'Thumbstick Left / Right: None');
  await h.tapMappingRowUntil('thumbstick_y', 'Gripper Analog');
  {
    const stB = await h.readState();
    if (stB.panel.mappingStatus !== 'Unsaved changes — Apply to save'
      && stB.panel.mappingStatus !== 'No unsaved changes') {
      fail(result, 'visual (B): status is not a concise unsaved/quiet line',
        { status: stB.panel.mappingStatus });
    }
  }
  await h.captureVisual('mapping-valid', {
    state: 'Custom Controller Mapping / valid draft',
    description: 'Six rows, concise unsaved status, Apply enabled',
  });
  await pinVisualMappingState(h, result, 'mapping-valid', { engages: 1 });
  // (C) two Clutches: Trigger None -> Clutch while Grip holds it. Red
  // block, Apply visibly disabled.
  await h.tapMappingRowUntil('trigger', 'Clutch');
  await h.captureVisual('mapping-two-clutch', {
    state: 'Custom Controller Mapping / two clutches',
    description: 'Red block, Apply visibly disabled',
  });
  {
    const rec = await pinVisualMappingState(h, result, 'mapping-two-clutch',
      { engages: 2 });
    if (!(typeof rec.status === 'string'
        && rec.status.indexOf('Clutch is assigned to multiple controls') !== -1)) {
      fail(result, 'visual (C): status is not the two-Clutch red block', rec);
    }
    if (!rec.afford || rec.afford.disabled !== true) {
      fail(result, 'visual (C): Apply is not disabled on the two-Clutch draft', rec);
    }
  }
  // (D) duplicate Gripper Analog: Trigger Clutch -> Gripper Analog joins
  // U/D. Amber warning, Apply enabled.
  await h.tapMappingRowUntil('trigger', 'Gripper Analog');
  await h.captureVisual('mapping-duplicate-analog', {
    state: 'Custom Controller Mapping / duplicate analog',
    description: 'Amber warning, Apply enabled',
  });
  {
    const rec = await pinVisualMappingState(h, result, 'mapping-duplicate-analog',
      { engages: 1, warnings: ['Warning: Gripper Analog is mapped to multiple controls'] });
    if (!rec.afford || rec.afford.disabled !== false) {
      fail(result, 'visual (D): Apply is not enabled on the duplicate warning draft', rec);
    }
  }
  // (E) mixed digital+analog wrist roll: first clear the Trigger analog
  // holder to None (so the gripper-duplicate warning does not swallow the
  // mixed-wrist line), then L/R -> Wrist Roll Analog and A/X ->
  // Wrist Roll Right (its cycle passes through Clutch transiently and ends
  // digital). Amber warning, Apply enabled, Grip still the only Clutch.
  await h.tapMappingRowUntil('trigger', 'None');
  await h.tapMappingRowUntil('thumbstick_x', 'Wrist Roll Analog');
  await h.tapMappingRowUntil('face_primary', 'Wrist Roll Right');
  await h.captureVisual('mapping-mixed-wrist', {
    state: 'Custom Controller Mapping / mixed wrist',
    description: 'Amber analog+button warning, Apply enabled',
  });
  {
    const rec = await pinVisualMappingState(h, result, 'mapping-mixed-wrist',
      { engages: 1,
        warnings: ['Warning: Wrist Roll has both analog and button controls'] });
    if (!rec.afford || rec.afford.disabled !== false) {
      fail(result, 'visual (E): Apply is not enabled on the mixed-wrist warning draft', rec);
    }
    if (rec.holder !== 'grip') {
      fail(result, 'visual (E): Grip is not the remaining Clutch', rec);
    }
  }
  const draftBeforeBack = await h.readState();
  await h.backFromMapping();
  const draftAfterBack = await h.readState();
  result.snapshots.draftDiscard = {
    before: draftBeforeBack.panel?.draft || null,
    after: draftAfterBack.panel?.draft || null,
    mappingOpen: !!draftAfterBack.panel?.mappingOpen,
    appliedUnchanged: JSON.stringify(draftBeforeBack.panel?.bindings || null)
      === JSON.stringify(draftAfterBack.panel?.bindings || null),
  };

  // (F) Natural Arc ON with the editor closed: the retired
  // wrist-compensation row stays absent while Natural Arc reads On.
  await h.setScheme('Standard');
  let arcState = (await h.readState()).runtime?.natural_wrist_arc || 'Off';
  const arcIsOn = (value) => value === true
    || String(value || '').trim().toLowerCase() === 'on';
  if (arcIsOn(arcState)) {
    const normalizeAck = await h.ev('window.__teleop.ackCount()');
    await h.clickRow('Natural Arc:', { prefix: true });
    await h.waitFor(async () => (await h.ev('window.__teleop.ackCount()')) > normalizeAck,
      { desc: 'Natural Arc Off normalization ack' });
    await h.settle();
  }
  const arcAck = await h.ev('window.__teleop.ackCount()');
  await h.clickRow('Natural Arc:', { prefix: true });
  await h.waitFor(async () => (await h.ev('window.__teleop.ackCount()')) > arcAck,
    { desc: 'Natural Arc On ack' });
  await h.settle();
  await h.captureVisual('arc-on-legacy-absent', {
    state: 'Controls / Natural Arc On',
    description: 'No retired wrist row; Natural Arc On readable',
  });

  // Leave the page in the ordinary baseline state for the final snapshot and
  // to make any failure reproduction easier to interpret.
  const offAck = await h.ev('window.__teleop.ackCount()');
  await h.clickRow('Natural Arc:', { prefix: true });
  await h.waitFor(async () => (await h.ev('window.__teleop.ackCount()')) > offAck,
    { desc: 'Natural Arc Off ack' });
  await h.settle();
  result.snapshots.visualCount = result.visual?.entries?.length || 0;
}

async function pinTestingState(h, result, name) {
  const st = await h.ev('window.__teleop.testingStatus()');
  result.snapshots.testingStates = result.snapshots.testingStates || {};
  result.snapshots.testingStates[name] = st;
  return st;
}

async function scen_b7_testing_visual(h, result, opts) {
  // Debug Testing-tab visual inspection (visual-only: no backend connect;
  // the Testing tab is pure client UI plus live text that only a backend
  // push can fill). Debug state comes from the harness page-server config
  // injection (TELEROBOT_D1B_DIAGNOSTICS in the suite process env, mirroring
  // the production per-GET injection). Testing is a 4th peer tab (Control |
  // General | Recording | Testing): there is no General-page entry and no
  // modal, so tab switches go through the tab strip (clickRow) and state
  // pins come from testingStatus()/testingInventory() (activeTab-derived),
  // never from the legacy page-side testingOpen/d1bOpen props (pinned
  // false). Debug OFF branch: one plain-controls capture, then return.
  // Debug ON: General-tab controls with the Testing tab; Testing tab;
  // embedded trace stopped; trace recording (Start through the real
  // ray/trigger path); save-blocked pin (Save stays production-disabled at
  // 0 records -- the fake stack cannot inject trace records, which come only
  // from real connected sends, and vr-button swallows disabled presses, so
  // the scenario pins the disabled affordance instead of clicking it);
  // a harness-safe Diagnostic Capture start-press probe (no backend is
  // connected, so the relay no-ops and writes nothing under captures/; the
  // disabled Stop press is asserted-not-clicked instead); Movement Clamps
  // preset/custom/mixed on the Control tab (real unified-row clicks for
  // High and Custom, a synthetic runtime_settings adoption for the legacy
  // Mixed split, one real press back to Medium); synthetic
  // telerobot-teleop-telemetry fixtures for live performance values and
  // stopped/recording capture lines (same window event the manager emits,
  // labeled injected-fixture per capture); a harness-only narrow-viewport
  // Testing capture; back via General.
  const inv0 = await h.ev('window.__teleop.testingInventory()');
  result.snapshots.testingDebug = {
    debug: !!(inv0 && inv0.debug),
    tabPresent: !!(inv0 && inv0.tabPresent),
  };
  if (!inv0 || !inv0.debug || !inv0.tabPresent) {
    if (inv0 && inv0.tabPresent) {
      fail(result, 'visual: Testing tab present while Debug is OFF', inv0);
    }
    await h.captureVisual('testing-debug-off-controls', {
      state: 'Controls / Debug OFF',
      description: 'Plain controls page, no Testing tab',
      producedBy: 'real',
      how: 'Debug-OFF run (no diagnostics flag); plain controls page as served',
    });
    await pinTestingState(h, result, 'testing-debug-off-controls');
    result.snapshots.visualCount = result.visual?.entries?.length || 0;
    return;
  }
  // (1) Debug ON normal controls: Testing is the 4th tab button -- unique,
  // visible, and NOT a General-group row.
  await h.clickRow('General');
  await sleep(400);
  await h.captureVisual('testing-debug-on-controls', {
    state: 'Controls / General / Debug ON',
    description: 'Normal controls with the 4th Testing tab',
    producedBy: 'real',
    how: 'Debug-ON run; real tab-strip press on General',
  });
  await pinTestingState(h, result, 'testing-debug-on-controls');
  {
    const inv = await h.ev('window.__teleop.testingInventory()');
    const tabs = (inv.buttons || []).filter((b) => b.label === 'Testing');
    if (tabs.length !== 1 || tabs[0].group !== 'tabs' || !tabs[0].visible) {
      fail(result, 'visual: Testing tab is not unique and visible', inv);
    }
    const rows = (inv.buttons || []).filter((b) => b.label === 'Testing' && b.group !== 'tabs');
    if (rows.length !== 0) {
      fail(result, 'visual: Testing leaked into a non-tab group', inv);
    }
  }
  // (cases 17-19) Movement Clamps via the unified Control-tab row (real clicks through
  // the ray/trigger path; the send no-ops while disconnected, so the label
  // -- not an ack -- is the pin). (17) Medium -> High with one press; (18)
  // High -> Custom with BOTH custom rows visible; (19) a legacy joint!=EE
  // split mirrored through the existing runtime_settings adoption path
  // (display-only Mixed); then one real Mixed press restores the Medium
  // baseline (Mixed resolves BOTH fields to Medium).
  await h.clickRow('Control');
  await sleep(400);
  const pinClamp = async (name) => {
    const audit = await h.ev('window.__teleop.clampAudit()');
    result.snapshots.testingClamps = result.snapshots.testingClamps || {};
    result.snapshots.testingClamps[name] = audit;
    return audit;
  };
  const waitClampLabel = (label) => h.waitFor(async () =>
    (await h.ev('window.__teleop.clampAudit()')).clampLabel === label,
  { desc: 'clamp label ' + label });
  await h.clickRow('Movement Clamps:', { prefix: true });
  await waitClampLabel('Movement Clamps: High');
  await sleep(450);
  await h.captureVisual('testing-clamps-high', {
    state: 'Controls / Movement Clamps High',
    description: 'Unified clamp row reads High after one real press',
    producedBy: 'real',
    how: 'real ray/trigger click on the unified Movement Clamps row (Medium -> High); disconnected send no-ops',
  });
  await pinTestingState(h, result, 'testing-clamps-high');
  {
    const rec = await pinClamp('testing-clamps-high');
    if (!rec || rec.clampLabel !== 'Movement Clamps: High') {
      fail(result, 'visual: clamp row does not read High after the real press', rec);
    }
  }
  await h.clickRow('Movement Clamps:', { prefix: true });
  await waitClampLabel('Movement Clamps: Custom');
  await sleep(450);
  await h.captureVisual('testing-clamps-custom', {
    state: 'Controls / Movement Clamps Custom',
    description: 'Joint Custom + EE Custom rows both visible',
    producedBy: 'real',
    how: 'real ray/trigger click on the unified row (High -> Custom); both custom rows show by production convention',
  });
  await pinTestingState(h, result, 'testing-clamps-custom');
  {
    const rec = await pinClamp('testing-clamps-custom');
    if (!rec || rec.clampLabel !== 'Movement Clamps: Custom'
      || rec.jointCustomVisible !== true || rec.eeCustomVisible !== true) {
      fail(result, 'visual: Custom clamps do not show both custom rows', rec);
    }
  }
  // (18b) Custom with long-ish numeric values via the panel's existing
  // runtime-settings state adoption (no keypad entry): Joint 87.5 deg and
  // EE 87.5 cm (= 875 mm). Labeled injected-fixture: a synthetic
  // telerobot-runtime-settings window event, not a backend push.
  await h.ev(`window.dispatchEvent(new CustomEvent('telerobot-runtime-settings', { detail: ${JSON.stringify({ type: 'runtime_settings_state', joint_movement_clamp: 'Custom', joint_movement_clamp_custom_deg: 87.5, end_effector_movement_clamp: 'Custom', end_effector_movement_clamp_custom_cm: 87.5 })} }))`);
  await h.waitFor(async () => {
    const audit = await h.ev('window.__teleop.clampAudit()');
    return audit && audit.clampLabel === 'Movement Clamps: Custom'
      && audit.jointCustomText === 'Joint Custom: 87.5 degrees'
      && audit.eeCustomText === 'EE Custom: 875 mm';
  }, { desc: 'long custom values adopted' });
  await sleep(450);
  await h.captureVisual('testing-clamps-custom-long-values', {
    state: 'Controls / Movement Clamps Custom long values',
    description: 'Joint Custom 87.5 deg + EE Custom 875 mm both visible',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-runtime-settings window event (joint Custom 87.5 deg, EE Custom 87.5 cm) through the panel state-adoption path; no backend push, no keypad entry',
  });
  await pinTestingState(h, result, 'testing-clamps-custom-long-values');
  {
    const rec = await pinClamp('testing-clamps-custom-long-values');
    if (!rec || rec.clampLabel !== 'Movement Clamps: Custom'
      || rec.jointCustomText !== 'Joint Custom: 87.5 degrees'
      || rec.eeCustomText !== 'EE Custom: 875 mm') {
      fail(result, 'visual: long Custom values did not adopt', rec);
    }
  }
  // (18c) Custom clamps + Control Scheme = Custom (same synthetic
  // adoption path: control_scheme Custom alongside the Custom clamp pair).
  await h.ev(`window.dispatchEvent(new CustomEvent('telerobot-runtime-settings', { detail: ${JSON.stringify({ type: 'runtime_settings_state', joint_movement_clamp: 'Custom', joint_movement_clamp_custom_deg: 87.5, end_effector_movement_clamp: 'Custom', end_effector_movement_clamp_custom_cm: 87.5, control_scheme: 'Custom' })} }))`);
  await h.waitFor(async () => {
    const audit = await h.ev('window.__teleop.clampAudit()');
    return audit && audit.clampLabel === 'Movement Clamps: Custom'
      && audit.scheme === 'Custom';
  }, { desc: 'Custom clamps with Custom scheme adopted' });
  await sleep(450);
  await h.captureVisual('testing-clamps-custom-scheme', {
    state: 'Controls / Movement Clamps Custom + Custom scheme',
    description: 'Custom clamp rows with Control Scheme Custom',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-runtime-settings window event (Custom clamp pair + control_scheme Custom) through the panel state-adoption path; no backend push',
  });
  await pinTestingState(h, result, 'testing-clamps-custom-scheme');
  {
    const rec = await pinClamp('testing-clamps-custom-scheme');
    if (!rec || rec.clampLabel !== 'Movement Clamps: Custom'
      || rec.scheme !== 'Custom'
      || rec.jointCustomVisible !== true || rec.eeCustomVisible !== true) {
      fail(result, 'visual: Custom clamps + Custom scheme did not adopt', rec);
    }
  }
  // (18d) Constrained headset layout for the Custom + Custom-scheme state:
  // narrow the viewport through the harness-only CDP seam, capture the live
  // Control tab, then restore the suite viewport.
  await h.setViewport(760, 900);
  await h.captureVisual('testing-clamps-custom-narrow', {
    state: 'Controls / Movement Clamps Custom constrained',
    description: 'Custom clamp stack at 760x900 (constrained headset view)',
    producedBy: 'real',
    how: 'harness-only CDP viewport switch to 760x900 on the live Control tab (Custom clamp pair + Custom scheme from the adoption fixtures); suite viewport restored after',
    viewport: '760x900',
  });
  await pinTestingState(h, result, 'testing-clamps-custom-narrow');
  {
    const rec = await pinClamp('testing-clamps-custom-narrow');
    if (!rec || rec.clampLabel !== 'Movement Clamps: Custom'
      || rec.jointCustomVisible !== true || rec.eeCustomVisible !== true) {
      fail(result, 'visual: Custom clamp rows missing in the constrained layout', rec);
    }
  }
  await h.resetViewport();
  await h.ev(`window.dispatchEvent(new CustomEvent('telerobot-runtime-settings', { detail: ${JSON.stringify({ type: 'runtime_settings_state', joint_movement_clamp: 'High', end_effector_movement_clamp: 'Low' })} }))`);
  await waitClampLabel('Movement Clamps: Mixed');
  // No settle(): the label flips synchronously in the adoption handler and
  // this visual-only scenario never connects (the controller sequence never
  // advances); captureVisual does its own frame/settle/re-frame.
  await sleep(700);
  await h.captureVisual('testing-clamps-mixed', {
    state: 'Controls / Movement Clamps Mixed',
    description: 'Display-only Mixed from a persisted joint!=EE split',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-runtime-settings window event (joint High, EE Low) through the panel state-adoption path; no backend push',
  });
  await pinTestingState(h, result, 'testing-clamps-mixed');
  {
    const rec = await pinClamp('testing-clamps-mixed');
    if (!rec || rec.clampLabel !== 'Movement Clamps: Mixed') {
      fail(result, 'visual: clamp row does not read Mixed for the joint!=EE split', rec);
    }
  }
  await h.clickRow('Movement Clamps:', { prefix: true });
  await waitClampLabel('Movement Clamps: Medium');
  await sleep(450);
  // (2, case 12) Testing tab via the tab strip (never a modal, no Back navigation).
  await h.clickRow('Testing');
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && st.activeTab === 'testing' && st.testingOpen === true;
  }, { desc: 'testing tab active' });
  await h.captureVisual('testing-page', {
    state: 'Testing tab',
    description: 'Embedded Teleop Trace + performance + Diagnostic Capture',
    producedBy: 'real',
    how: 'real tab-strip press on Testing; no backend push (performance unavailable, capture Stopped)',
  });
  await pinTestingState(h, result, 'testing-page');
  // (3) Embedded Teleop Trace, stopped (no modal opens: d1bOpen stays false).
  await h.captureVisual('testing-trace-stopped', {
    state: 'Teleop Trace / stopped',
    description: 'Stopped status, Start enabled, Save disabled at 0 records',
    producedBy: 'real',
    how: 'no state change from the Testing tab pin; embedded trace reads Stopped with zero records',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-trace-stopped');
    if (!rec || typeof rec.status !== 'string' || rec.status.indexOf('Stopped') !== 0) {
      fail(result, 'visual: embedded trace does not read Stopped on the Testing tab', rec);
    }
    if (!rec || rec.d1bOpen !== false) {
      fail(result, 'visual: trace modal state leaked into the tab model', rec);
    }
  }
  // (case 13) Teleop Trace section: the embedded controls (Start / Stop /
  // Save / Download rows) visible on the Testing tab. No state change --
  // the Testing tab as left by the stopped-trace pin; rows pinned read-only
  // from the existing testing inventory (labels + visibility bits).
  await h.captureVisual('testing-trace-section', {
    state: 'Testing / Teleop Trace section',
    description: 'Embedded trace rows visible; Start enabled, Save disabled at 0 records',
    producedBy: 'real',
    how: 'no state change from the stopped-trace pin; trace rows pinned read-only via testingInventory',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-trace-section');
    if (!rec || typeof rec.status !== 'string' || rec.status.indexOf('Stopped') !== 0) {
      fail(result, 'visual: trace section does not read Stopped', rec);
    }
    const inv = await h.ev('window.__teleop.testingInventory()');
    const labels = ((inv && inv.buttons) || [])
      .filter((b) => b.group === 'testing' && b.visible)
      .map((b) => b.label);
    result.snapshots.testingTraceSection = { status: rec && rec.status, labels };
    for (const want of ['Start Trace', 'Stop Trace', 'Save Trace to PC']) {
      if (labels.indexOf(want) === -1) {
        fail(result, 'visual: trace section misses embedded row ' + want, inv);
      }
    }
  }
  // (4) Trace recording via the real Start press.
  await h.clickTesting('Start Trace', 'testing');
  await h.waitFor(async () => (await h.ev('window.__teleop.testingStatus()')).recording === true,
    { desc: 'trace recording' });
  await h.captureVisual('testing-trace-recording', {
    state: 'Teleop Trace / recording',
    description: 'Recording status after the real Start press',
    producedBy: 'real',
    how: 'real ray/trigger press on Start Trace in the Testing group',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-trace-recording');
    if (!rec || typeof rec.status !== 'string' || rec.status.indexOf('Recording') !== 0) {
      fail(result, 'visual: embedded trace does not read Recording after Start', rec);
    }
  }
  // (5) Stop, then pin the save block: zero records (nothing is connected,
  // so no real sends exist) keeps Save production-disabled.
  await h.clickTesting('Stop Trace', 'testing');
  await h.waitFor(async () => (await h.ev('window.__teleop.testingStatus()')).recording === false,
    { desc: 'trace stopped' });
  await h.captureVisual('testing-trace-save-blocked', {
    state: 'Teleop Trace / save blocked',
    description: 'Save disabled at 0 records; long save text not injectable',
    producedBy: 'real',
    how: 'real ray/trigger press on Stop Trace; Save stays production-disabled at 0 records (pinned, never clicked)',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-trace-save-blocked');
    if (!rec || rec.saveDisabled !== true) {
      fail(result, 'visual: Save Trace to PC is not disabled at 0 records', rec);
    }
  }
  // (5b) Diagnostic Capture, harness-safe only: this visual-only scenario
  // never connects, so the Start Capture press fires through the real
  // ray/trigger path but the relay no-ops (not connected: warn + false,
  // nothing sent, nothing written under captures/). The status must stay
  // truthfully Stopped and Stop must stay disabled (its press is asserted,
  // never clicked: vr-button would swallow it as fired:false). A real
  // start/stop against a live backend would pollute captures/ and is
  // therefore stubbed/skipped here by design.
  {
    const res = await h.ev(
      'window.__teleop.clickTestingButton("Start Capture", "testing", 150)', true);
    if (!res || !res.ok || !res.fired) {
      fail(result, 'visual: Start Capture press did not fire', res);
    }
    await sleep(250);
    const after = await h.ev('window.__teleop.testingStatus()');
    if (!after || after.captureStatus !== 'Stopped') {
      fail(result, 'visual: capture status is not truthfully Stopped without a backend push', after);
    }
    if (!after || after.captureStopDisabled !== true) {
      fail(result, 'visual: Stop Capture is not disabled while capture is inactive', after);
    }
    result.snapshots.testingCaptureProbe = {
      startFired: true,
      stopSkippedDisabled: true,
      captureStatus: after && after.captureStatus,
    };
  }
  // (cases 14-16) Synthetic teleop_telemetry fixtures: the Testing tab only
  // renders numeric performance rows and a Recording capture line from a
  // backend teleop_telemetry push, and this visual-only scenario never
  // connects -- so each state below is produced by dispatching the SAME
  // window event the manager emits on a real push
  // (telerobot-teleop-telemetry, full teleop_telemetry shape), labeled as an
  // injected fixture in the capture metadata. The panel caches the last
  // valid sample, so later Testing captures keep showing the fixture until
  // the run ends (noted per capture).
  const teleopMetricsFixture = {
    actual_hz: 90.0, work_ms: 3.2, jitter_p95_ms: 1.1,
    quest_receive_age_ms: 12.4, overruns: 0, cycle_count: 48210,
    ik_ms: 0.8, robot_read_ms: 1.2, robot_send_ms: 0.9, command_path_ms: 2.6,
  };
  const dispatchTelemetry = (detail) => h.ev(
    `window.dispatchEvent(new CustomEvent('telerobot-teleop-telemetry', { detail: ${
      JSON.stringify(detail)} }))`);
  // (case 14) Live performance WITH VALUES (active session sample, rows).
  await dispatchTelemetry({ type: 'teleop_telemetry', active: true,
    teleop_metrics: teleopMetricsFixture, capture: { active: false } });
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    const row = (st && st.perfRows || []).find((r) => r.key === 'actual');
    return st && st.perfStatus === 'Active'
      && row && typeof row.value === 'string' && row.value.indexOf('90.0 Hz') !== -1;
  }, { desc: 'injected live perf values' });
  await h.captureVisual('testing-perf-live-values', {
    state: 'Testing / Teleop Performance live',
    description: 'Numeric performance rows (Active, 90 Hz, work/jitter/overruns/quest-age/IK/read/send/command)',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-teleop-telemetry window event (active sample, full metrics) -- same shape the manager emits; no backend connected',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-perf-live-values');
    const row = (rec && rec.perfRows || []).find((r) => r.key === 'actual');
    if (!rec || rec.perfStatus !== 'Active'
      || !row || typeof row.value !== 'string' || row.value.indexOf('90.0 Hz') === -1) {
      fail(result, 'visual: performance does not show the injected live values', rec);
    }
  }
  // (case 15) Diagnostic Capture stopped status on a completed-session
  // sample (last-valid perf retained, capture truthfully Stopped).
  await dispatchTelemetry({ type: 'teleop_telemetry', active: false,
    teleop_metrics: teleopMetricsFixture, capture: { active: false } });
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && st.perfStatus === 'Last session (completed)'
      && st.captureStatus === 'Stopped';
  }, { desc: 'injected completed-session stopped capture' });
  await h.captureVisual('testing-capture-stopped', {
    state: 'Testing / Diagnostic Capture stopped',
    description: 'Stopped capture status with last-valid completed-session performance',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-teleop-telemetry window event (completed-session sample, capture inactive) -- same shape the manager emits; no backend connected',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-capture-stopped');
    if (!rec || rec.captureStatus !== 'Stopped') {
      fail(result, 'visual: capture status is not Stopped on the injected completed sample', rec);
    }
    if (!rec || rec.perfStatus !== 'Last session (completed)') {
      fail(result, 'visual: completed-session perf not retained with stopped capture', rec);
    }
  }
  // (case 16) Diagnostic Capture recording status (same synthetic-event
  // technique with an active capture; both telemetry + capture populated).
  await dispatchTelemetry({ type: 'teleop_telemetry', active: true,
    teleop_metrics: teleopMetricsFixture,
    capture: { active: true, samples: 18432, duration_s: 96.4 } });
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && typeof st.captureStatus === 'string'
      && st.captureStatus.indexOf('Recording · 18432 samples · 96.4 s') !== -1;
  }, { desc: 'injected recording capture status' });
  await h.captureVisual('testing-capture-recording', {
    state: 'Testing / Diagnostic Capture recording',
    description: 'Recording capture line with sample count and duration (telemetry + capture both populated)',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-teleop-telemetry window event (active capture: 18432 samples, 96.4 s) -- same shape the manager emits; no backend connected',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-capture-recording');
    if (!rec || typeof rec.captureStatus !== 'string'
      || rec.captureStatus.indexOf('Recording') !== 0) {
      fail(result, 'visual: capture status does not read Recording on the injected sample', rec);
    }
  }
  // (case 16b) Completed capture with the SHORT basename
  // (quest_motion_20261005_081630): status Stopped, name basename-only.
  await dispatchTelemetry({ type: 'teleop_telemetry', active: false,
    teleop_metrics: teleopMetricsFixture,
    capture: { active: false, path: 'captures/quest_motion_20261005_081630' } });
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && st.captureStatus === 'Stopped'
      && st.captureName === 'Last capture: quest_motion_20261005_081630';
  }, { desc: 'injected short-name completed capture' });
  await h.captureVisual('testing-capture-short-name', {
    state: 'Testing / Diagnostic Capture short name',
    description: 'Completed capture shows the directory basename only',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-teleop-telemetry window event (completed sample, path captures/quest_motion_20261005_081630); panel renders basename only',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-capture-short-name');
    if (!rec || rec.captureName !== 'Last capture: quest_motion_20261005_081630') {
      fail(result, 'visual: short capture name not basename-only', rec);
    }
  }
  // (case 16c) LONG capture identifier: basename-only, wrapped height
  // reserved, no absolute path in-headset.
  await dispatchTelemetry({ type: 'teleop_telemetry', active: false,
    teleop_metrics: teleopMetricsFixture,
    capture: { active: false,
      path: '/data/captures/quest_motion_20261005_081630_extra_long_identifier_12345' } });
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && st.captureName
      === 'Last capture: quest_motion_20261005_081630_extra_long_identifier_12345';
  }, { desc: 'injected long-name completed capture' });
  await h.captureVisual('testing-capture-long-name', {
    state: 'Testing / Diagnostic Capture long name',
    description: 'LONG capture identifier renders basename-only with wrapped height reserved',
    producedBy: 'injected-fixture',
    how: 'synthetic telerobot-teleop-telemetry window event (completed sample, long absolute path); panel renders basename only',
  });
  {
    const rec = await pinTestingState(h, result, 'testing-capture-long-name');
    if (!rec || rec.captureName
      !== 'Last capture: quest_motion_20261005_081630_extra_long_identifier_12345') {
      fail(result, 'visual: long capture name not basename-only', rec);
    }
  }
  // (case 16d) LONG save-error text (2 wrapped lines at wrap-count 42):
  // worst-case trace save reservation with full metrics retained.
  await h.ev(`(() => { try {
    const pel = document.querySelector('#websocket-panel');
    const p = pel && pel.components ? pel.components['websocket-panel'] : null;
    if (p && typeof p._setD1bSaveResult === 'function') {
      p._setD1bSaveResult('Save failed · PC write error: disk quota exceeded here, retry now!', 'error');
      return true;
    }
    return false;
  } catch (e) { return false; } })()`);
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && typeof st.saveResult === 'string' && st.saveResult.length > 42;
  }, { desc: 'injected long save-error text' });
  await h.captureVisual('testing-trace-long-save', {
    state: 'Testing / Teleop Trace long save error',
    description: 'Two-line save-error text with full metrics retained (worst-case save reservation)',
    producedBy: 'injected-fixture',
    how: 'page-side _setD1bSaveResult with a 2-line save-error string while full telemetry rows are cached; layout only, no backend',
  });
  await pinTestingState(h, result, 'testing-trace-long-save');
  // (case 20) Constrained headset layout: narrow the viewport through the
  // harness-only CDP seam, settle, capture the Testing tab (which still
  // shows the injected recording fixture from the panel cache), then
  // restore the suite viewport before the closing capture.
  await h.setViewport(760, 900);
  await h.captureVisual('testing-narrow', {
    state: 'Testing / constrained narrow viewport',
    description: 'Testing tab at 760x900 (constrained headset view)',
    producedBy: 'real',
    how: 'harness-only CDP viewport switch to 760x900 on the live Testing tab (injected capture-recording fixture retained from the panel cache); suite viewport restored after',
    viewport: '760x900',
  });
  await pinTestingState(h, result, 'testing-narrow');
  await h.resetViewport();
  // (6) Back to the normal tab pages via the General tab.
  await h.clickRow('General');
  await sleep(450);
  await h.waitFor(async () => {
    const st = await h.ev('window.__teleop.testingStatus()');
    return st && st.activeTab === 'general' && st.testingOpen === false;
  }, { desc: 'testing back to general tab' });
  await h.captureVisual('testing-back-to-controls', {
    state: 'Controls / back to normal',
    description: 'Normal tab pages after leaving Testing',
    producedBy: 'real',
    how: 'real tab-strip press on General; clamps restored to Medium before the Testing tab was opened',
  });
  await pinTestingState(h, result, 'testing-back-to-controls');
  result.snapshots.visualCount = result.visual?.entries?.length || 0;
}

async function scen_browser_gripper_precedence(h, result, opts) {
  // Real-gamepad gripper arbitration precedence (kept out of the matrix so
  // the matrix ack/phase shape stays stable): digital gripper actions win
  // over analog holders while held; a digital press INTERRUPTS analog
  // ownership (rising edge clears the owner); release falls to exactly
  // neutral 0.5 and the old analog command never resumes — only a
  // deliberate post-release re-move beyond epsilon reacquires; both
  // digitals cancel to neutral. Exact wire values are asserted page-side
  // per step; the suite proves the open/close/neutral directions from the
  // server JSONL excursion.
  // A (GP-A: Grip clutch, Trigger analog, A/X Open): trigger 0.25 active
  // -> Open press takes over at 1.0 -> release -> 0.5 holds (no resume) ->
  // deliberate re-move to 0.6 reacquires -> back to 0.25 closes.
  // B (GP-B: Grip clutch, U/D analog, B/Y Close): stick U/D 0.75 active
  // -> Close press takes over at 0.0 -> release -> 0.5 holds (no resume) ->
  // deliberate re-move to 0.25 reacquires -> back to 0.75 re-opens.
  // C (GP-C: Trigger clutch, Grip analog, A/X Open): grip 0.75 active ->
  // Open press takes over at 1.0 -> release -> 0.5 holds (no resume) ->
  // deliberate re-move to 0.75 reacquires -> grip 0.0 closes. This also
  // proves the Grip analog feed end-to-end in the browser (fake button[1]
  // value -> production gripAnalogValue -> wire trigger).
  // D (GP-D: Trigger clutch, Grip + U/D analog, A/X Open, B/Y Close):
  // grip 0.25 owns, then stick 0.75 steals as last mover; digital wins
  // while held; release falls to neutral 0.5 with ownership cancelled;
  // deliberate grip re-move to 0.25 reacquires; both digitals hold neutral
  // 0.5; single digital still wins on partial release; final release falls
  // to neutral 0.5 and a final deliberate grip re-move to 0.0 reacquires.
  // The Custom scheme switch comes first (matrix preamble pattern, so
  // drafts seed scheme=Custom); exactly 4 Applies follow it.
  await h.ensureConnected();
  await h.setScheme('Custom');
  const ackBase = await h.ev('window.__teleop.ackCount()');
  async function steadyAnalogWindow(name, value) {
    // Steady-state evidence window (same latency rationale as MX-H/MX-I):
    // the transition is proven by the wait above; the window covers only
    // the settled span.
    await sleep(150);
    const w0 = (await h.readState()).sequence;
    await sleep(400);
    const q = await h.readState();
    if (!q.hands.right.engaged) {
      fail(result, `prec: disengaged mid-window ${name}`, q.hands.right);
    }
    if (Math.abs(q.hands.right.resolved.trigger - value) > 1e-9) {
      fail(result, `prec: wire ${q.hands.right.resolved.trigger} != ${value} in ${name}`,
        q.hands.right.resolved);
    }
    phaseSeq(result, name, w0, q.sequence, { enabled: true, trigger: value, joystickX: 0 });
    return q;
  }

  // A: Trigger-analog under a Grip clutch vs digital Open.
  await buildCustomMap(h, result, 'GP-A', 'grip', [
    ['trigger', 'Gripper Analog'],
    ['face_primary', 'Gripper Open'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'None'],
  ]);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: false, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'prec A grip engage' });
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.25 })})`);
  await mxWaitResolvedTrigger(h, 0.25, 'prec A analog synthesis');
  await steadyAnalogWindow('prec_trig_analog', 0.25);
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'primary', true);
    await mxWaitResolvedTrigger(h, 1.0, 'prec A digital takeover');
    await sleep(450);
    const q = await h.readState();
    phaseSeq(result, 'prec_trig_open', w0, q.sequence,
      { enabled: true, trigger: 1.0, joystickX: 0 });
    // Release: the wire must fall to exactly neutral and HOLD there — the
    // interrupted trigger command never resumes on its own.
    await mxFace(h, 'primary', false);
    await mxWaitResolvedTrigger(h, 0.5, 'prec A release neutral');
  }
  await steadyAnalogWindow('prec_trig_release', 0.5);
  // Deliberate re-move reacquires: 0.25 -> 0.6 is far beyond epsilon.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.6 })})`);
  await mxWaitResolvedTrigger(h, 0.6, 'prec A deliberate re-move');
  await steadyAnalogWindow('prec_trig_reacquire', 0.6);
  // ...and back to 0.25 closes from the saturated gripper (close excursion).
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.25 })})`);
    await mxWaitResolvedTrigger(h, 0.25, 'prec A reacquire-close move');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec A: disengaged mid resume', q.hands.right);
    phaseSeq(result, 'prec_trig_reacquire_close', w0, q.sequence,
      { enabled: true, trigger: 0.25, joystickX: 0 });
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0 })})`);
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);

  // B: Thumbstick-analog under a Grip clutch vs digital Close.
  await buildCustomMap(h, result, 'GP-B', 'grip', [
    ['trigger', 'None'],
    ['face_primary', 'None'],
    ['face_secondary', 'Gripper Close'],
    ['thumbstick_y', 'Gripper Analog'],
    ['thumbstick_x', 'None'],
  ]);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: false, primary: false, secondary: false })})`);
  await h.ev(`window.__teleop.stick('right', 0, 0)`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'prec B grip engage' });
  await h.settle({ minFrames: 3 });
  // Raw axis[1] -0.5 reads UP (+0.5 via the Y-up sign) -> (0.5+1)/2 = 0.75.
  await h.ev(`window.__teleop.stick('right', 0, -0.5)`);
  await mxWaitResolvedTrigger(h, 0.75, 'prec B analog synthesis');
  await steadyAnalogWindow('prec_stick_analog', 0.75);
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'secondary', true);
    await mxWaitResolvedTrigger(h, 0.0, 'prec B digital takeover');
    await sleep(450);
    const q = await h.readState();
    phaseSeq(result, 'prec_stick_close', w0, q.sequence,
      { enabled: true, trigger: 0.0, joystickX: 0 });
    // Release: the wire must fall to exactly neutral and HOLD there — the
    // interrupted stick command never resumes on its own.
    await mxFace(h, 'secondary', false);
    await mxWaitResolvedTrigger(h, 0.5, 'prec B release neutral');
  }
  await steadyAnalogWindow('prec_stick_release', 0.5);
  // Deliberate re-move reacquires: Y -0.5 (0.75) -> Y 0.5 (0.25) is far
  // beyond epsilon.
  await h.ev(`window.__teleop.stick('right', 0, 0.5)`);
  await mxWaitResolvedTrigger(h, 0.25, 'prec B deliberate re-move');
  await steadyAnalogWindow('prec_stick_reacquire', 0.25);
  // ...and back to Y -0.5 re-opens from the closed gripper (open excursion).
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', 0, -0.5)`);
    await mxWaitResolvedTrigger(h, 0.75, 'prec B reacquire-open move');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec B: disengaged mid resume', q.hands.right);
    phaseSeq(result, 'prec_stick_reacquire_open', w0, q.sequence,
      { enabled: true, trigger: 0.75, joystickX: 0 });
  }
  await h.ev(`window.__teleop.stick('right', 0, 0)`);
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);

  // C: Grip-analog under a Trigger clutch vs digital Open (Grip feed proof).
  // The backend gripper is velocity-driven (wire>0.5 opens, <0.5 closes,
  // ==0.5 holds), so any sustained drive saturates it: each open-excursion
  // below is deliberately preceded by a full close-drive.
  await buildCustomMap(h, result, 'GP-C', 'trigger', [
    ['grip', 'Gripper Analog'],
    ['face_primary', 'Gripper Open'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'None'],
  ]);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: 0.75, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'prec C trigger engage' });
  await h.settle({ minFrames: 3 });
  await mxWaitResolvedTrigger(h, 0.75, 'prec C analog synthesis');
  await steadyAnalogWindow('prec_grip_analog', 0.75);
  // Close-drive to 0 first (grip 0.0 owns outright, single holder).
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.0 })})`);
    await mxWaitResolvedTrigger(h, 0.0, 'prec C close drive');
    await sleep(1300);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec C: disengaged mid close-drive', q.hands.right);
    phaseSeq(result, 'prec_grip_close', w0, q.sequence,
      { enabled: true, trigger: 0.0, joystickX: 0 });
  }
  // Open press from the fully-closed gripper: digital takes over at 1.0.
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'primary', true);
    await mxWaitResolvedTrigger(h, 1.0, 'prec C digital takeover');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec C: disengaged mid open', q.hands.right);
    phaseSeq(result, 'prec_grip_open', w0, q.sequence,
      { enabled: true, trigger: 1.0, joystickX: 0 });
    // Release: the wire must fall to exactly neutral and HOLD there — the
    // interrupted grip command never resumes on its own.
    await mxFace(h, 'primary', false);
    await mxWaitResolvedTrigger(h, 0.5, 'prec C release neutral');
  }
  await steadyAnalogWindow('prec_grip_release', 0.5);
  // Deliberate re-move reacquires: grip 0.0 -> 0.75 is far beyond epsilon
  // (holding 0.0 would stay neutral — the same value never reacquires).
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.75 })})`);
  await mxWaitResolvedTrigger(h, 0.75, 'prec C deliberate re-move');
  await steadyAnalogWindow('prec_grip_reacquire', 0.75);
  // ...and grip 0.0 closes from the saturated gripper (close excursion),
  // parking the wire at 0.0 for the part-D entry.
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.0 })})`);
    await mxWaitResolvedTrigger(h, 0.0, 'prec C reacquire-close move');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec C: disengaged mid resume', q.hands.right);
    phaseSeq(result, 'prec_grip_reacquire_close', w0, q.sequence,
      { enabled: true, trigger: 0.0, joystickX: 0 });
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: 0 })})`);
  await sleep(300);

  // D: two analog owners + both digitals under a Trigger clutch.
  await buildCustomMap(h, result, 'GP-D', 'trigger', [
    ['grip', 'Gripper Analog'],
    ['face_primary', 'Gripper Open'],
    ['face_secondary', 'Gripper Close'],
    ['thumbstick_y', 'Gripper Analog'],
    ['thumbstick_x', 'None'],
  ]);
  {
    const recD = (result.snapshots.mx_maps || []).filter((m) => m.name === 'GP-D')[0] || {};
    if (!(typeof recD.preNotice === 'string'
        && recD.preNotice.indexOf('Gripper Analog is mapped to multiple controls') !== -1)) {
      fail(result, 'prec D: duplicate-analog draft shows no multiple-controls warning', recD);
    }
    if (recD.applyEnabled !== true) {
      fail(result, 'prec D: Apply not enabled on the duplicate-analog warning draft', recD);
    }
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: 0, primary: false, secondary: false })})`);
  await h.ev(`window.__teleop.stick('right', 0, 0)`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'prec D trigger engage' });
  await h.settle({ minFrames: 3 });
  // Positioning preamble (unrecorded): the entry gripper sits at 0 (the
  // part-C cleanup parks the wire at 0.0, which keeps driving it closed),
  // so open fully first on the same source; the recorded 0.25 window below
  // then proves the close excursion from ~100. Ownership stays grip throughout.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.75 })})`);
  await mxWaitResolvedTrigger(h, 0.75, 'prec D positioning open');
  await sleep(1300);
  // Grip 0.25 owns first from the rest baselines, closing fully from the
  // saturated entry (close excursion proves the first owner end to end)...
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.25 })})`);
    await mxWaitResolvedTrigger(h, 0.25, 'prec D grip ownership');
    await sleep(1300);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid grip-drive', q.hands.right);
    phaseSeq(result, 'prec_multi_grip', w0, q.sequence,
      { enabled: true, trigger: 0.25, joystickX: 0 });
  }
  // ...then the stick moves last and steals it, opening from fully closed.
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.stick('right', 0, -0.5)`);
    await mxWaitResolvedTrigger(h, 0.75, 'prec D stick steal');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid stick-drive', q.hands.right);
    phaseSeq(result, 'prec_multi_stick', w0, q.sequence,
      { enabled: true, trigger: 0.75, joystickX: 0 });
  }
  // ...then grip 0.0 steals back and closes fully, positioning the digital
  // takeover from fully closed.
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.0 })})`);
    await mxWaitResolvedTrigger(h, 0.0, 'prec D grip steal-back');
    await sleep(1300);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid steal-back', q.hands.right);
    phaseSeq(result, 'prec_multi_regrip', w0, q.sequence,
      { enabled: true, trigger: 0.0, joystickX: 0 });
  }
  // Digital wins while held; release falls to exactly neutral 0.5 with
  // analog ownership cancelled (the interrupted grip-0.0 owner never
  // resumes on its own).
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'primary', true);
    await mxWaitResolvedTrigger(h, 1.0, 'prec D digital takeover');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid open', q.hands.right);
    phaseSeq(result, 'prec_multi_open', w0, q.sequence,
      { enabled: true, trigger: 1.0, joystickX: 0 });
    await mxFace(h, 'primary', false);
    await mxWaitResolvedTrigger(h, 0.5, 'prec D release neutral');
  }
  await steadyAnalogWindow('prec_multi_release', 0.5);
  // Deliberate re-move: grip 0.0 -> 0.25 acquires and closes from the
  // saturated gripper (close excursion).
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.25 })})`);
    await mxWaitResolvedTrigger(h, 0.25, 'prec D deliberate re-move');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid reacquire', q.hands.right);
    phaseSeq(result, 'prec_multi_reacquire', w0, q.sequence,
      { enabled: true, trigger: 0.25, joystickX: 0 });
  }
  // Both digitals cancel to neutral; the suite asserts hold-steadiness
  // without the action tail so the post-window releases (which legitimately
  // move the gripper again) cannot contaminate the metric.
  {
    const w0 = (await h.readState()).sequence;
    await mxFace(h, 'primary', true);
    await mxFace(h, 'secondary', true);
    await mxWaitResolvedTrigger(h, 0.5, 'prec D both-digital neutral');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid both-hold', q.hands.right);
    phaseSeq(result, 'prec_multi_both', w0, q.sequence,
      { enabled: true, trigger: 0.5, joystickX: 0 });
    await mxFace(h, 'secondary', false);
    await mxWaitResolvedTrigger(h, 1.0, 'prec D single digital still wins');
    let qs = await h.readState();
    if (!qs.hands.right.engaged) {
      fail(result, 'prec D: clutch disengaged at secondary release (trigger held throughout)',
        qs.hands.right);
    }
    await mxFace(h, 'primary', false);
    await mxWaitResolvedTrigger(h, 0.5, 'prec D final release neutral');
    qs = await h.readState();
    if (!qs.hands.right.engaged) {
      fail(result, 'prec D: clutch disengaged at primary release (trigger held throughout)',
        qs.hands.right);
    }
  }
  await steadyAnalogWindow('prec_multi_final_release', 0.5);
  // Final deliberate re-move: grip 0.25 -> 0.0 acquires and closes (close
  // excursion from whatever the brief single-open above reached).
  {
    const w0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ grip: 0.0 })})`);
    await mxWaitResolvedTrigger(h, 0.0, 'prec D final re-move');
    await sleep(450);
    const q = await h.readState();
    if (!q.hands.right.engaged) fail(result, 'prec D: disengaged mid final reacquire', q.hands.right);
    phaseSeq(result, 'prec_multi_final_reacquire', w0, q.sequence,
      { enabled: true, trigger: 0.0, joystickX: 0 });
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: 0 })})`);
  await h.ev(`window.__teleop.stick('right', 0, 0)`);
  await sleep(300);
  // Ack hygiene: exactly the 4 Applies (GP-A/B/C/D) reached the backend.
  {
    const acksAfter = await h.ev('window.__teleop.ackCount()');
    const delta = acksAfter - ackBase;
    result.snapshots.gripperPrecedence = { applyDelta: delta };
    if (delta !== 4) {
      fail(result, 'prec: ack delta is not exactly the 4 Applies',
        { applyDelta: delta });
    }
  }
}

async function scen_browser_mapping_suppression(h, result, opts) {
  // Mapping-editor suspension: while the Custom Controller Mapping
  // sub-page is open, robot teleoperation is SUSPENDED for every scheme
  // (Standard included — Standard never had the UI-interaction gate, so
  // this scenario runs the Standard grip clutch throughout A-D) and every
  // engage input. Runs under the default Standard map (zero Applies until
  // part E builds exactly one Custom map, MS-A):
  // A. engage -> open the editor via the real nav row while the clutch is
  //    held -> immediate release; the robot holds (engaged false,
  //    enabled false, trigger 0.5, joystickX 0, no motion frames).
  // B. while open: Grip squeeze + Trigger 1.0 + A/X + B/Y + both
  //    thumbstick axes -> zero robot control output (wire pins page-side +
  //    server-side zero/excursion holds).
  // C. exit via Back while the clutch is physically held -> still no
  //    motion; release + fresh press -> motion resumes.
  // D. repeat the exit via the Control/General/Recording tabs (discard
  //    loop, clutch held, zero backend traffic, applied map unchanged) ->
  //    no motion until release + fresh press each time.
  // E. gripper mappings (analog + digital combo, MS-A) stay neutral 0.5
  //    while the editor is open and resume after exit + fresh press.
  await h.ensureConnected();
  await h.setScheme('Standard');
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  const gripHold = () => h.ev(`window.__teleop.grip('right', true)`);
  const gripRelease = () => h.ev(`window.__teleop.grip('right', false)`);
  const sup = result.snapshots.mappingSuppression = { exits: [] };
  async function steadyWindow(name, expect) {
    // Steady-state evidence window: server frames catch up first, then the
    // window covers only the settled span (same latency rationale as the
    // MX-H/MX-I sweeps).
    await sleep(150);
    const w0 = (await h.readState()).sequence;
    await sleep(450);
    const q = await h.readState();
    phaseSeq(result, name, w0, q.sequence, expect);
    return q;
  }
  async function moveXProvesMotion(tag) {
    for (let i = 1; i <= 4; i++) {
      const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
      await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
      await sleep(120);
    }
    const s = await h.readState();
    if (!s.hands.right.engaged) fail(result, `${tag}: disengaged after motion`, s.hands.right);
    return s;
  }

  // A. Engage under Standard, then open the editor with the clutch held.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await gripHold();
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'mapping-suppression engage' });
  await h.settle({ minFrames: 3 });
  await openMappingIfNeeded(h);
  await h.settle({ minFrames: 5 });
  {
    const s = await h.readState();
    if (!s.panel.mappingOpen) fail(result, 'mapping-suppression A: editor did not open', s.panel);
    if (s.hands.right.engaged) {
      fail(result, 'mapping-suppression A: still engaged with the editor open', s.hands.right);
    }
    if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9) {
      fail(result, 'mapping-suppression A: resolved trigger not pinned 0.5',
        s.hands.right.resolved);
    }
    if (s.hands.right.resolved.joystickX !== 0) {
      fail(result, 'mapping-suppression A: resolved joystickX not pinned 0',
        s.hands.right.resolved);
    }
    sup.openRelease = { mappingOpen: !!s.panel.mappingOpen,
      engaged: !!s.hands.right.engaged,
      trigger: s.hands.right.resolved.trigger,
      joystickX: s.hands.right.resolved.joystickX };
  }
  await steadyWindow('mapping_open_hold',
    { enabled: false, trigger: 0.5, joystickX: 0, hold: true });

  // B. Every motion source at once while open: Grip (held) + Trigger 1.0 +
  // A/X + B/Y + both stick axes. Physical state must show the held values
  // (the suppression is real, not absent input); resolved/wire stays pinned.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.ev(`window.__teleop.press('right', 'primary', true)`);
  await h.ev(`window.__teleop.press('right', 'secondary', true)`);
  await h.ev(`window.__teleop.stick('right', 0.6, -0.6)`);
  await h.settle({ minFrames: 3 });
  {
    const s = await h.readState();
    const phys = s.hands.right.physical || {};
    if (phys.grip !== true || phys.trigger !== 1.0
        || phys.buttonA !== true || phys.buttonB !== true
        || phys.joystickX !== 0.6 || phys.joystickY !== -0.6) {
      fail(result, 'mapping-suppression B: inputs not physically held', phys);
    }
    if (s.hands.right.engaged) {
      fail(result, 'mapping-suppression B: engaged by held inputs while open', s.hands.right);
    }
    if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9
        || s.hands.right.resolved.joystickX !== 0) {
      fail(result, 'mapping-suppression B: resolved pins not neutral while open',
        s.hands.right.resolved);
    }
    sup.inputsBlocked = { engaged: !!s.hands.right.engaged,
      trigger: s.hands.right.resolved.trigger,
      joystickX: s.hands.right.resolved.joystickX, physical: phys };
  }
  await steadyWindow('mapping_open_inputs_blocked',
    { enabled: false, trigger: 0.5, joystickX: 0, hold: true });
  // Park the non-clutch inputs (the grip clutch stays held for part C).
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0 })})`);
  await h.ev(`window.__teleop.press('right', 'primary', false)`);
  await h.ev(`window.__teleop.press('right', 'secondary', false)`);
  await h.ev(`window.__teleop.stick('right', 0, 0)`);
  await h.settle({ minFrames: 3 });

  // C. Exit via Back with the clutch physically held: still no motion;
  // release + fresh press resumes motion.
  {
    const sPre = await h.readState();
    if (!sPre.hands.right.physical.grip) {
      fail(result, 'mapping-suppression C: clutch not held before Back', sPre.hands.right);
    }
    const ack0 = await h.ev('window.__teleop.ackCount()');
    const st0 = await h.ev('window.__teleop.stateCount()');
    const appliedBefore = JSON.stringify(sPre.panel.bindings || null);
    await h.backFromMapping();
    const s = await h.readState();
    const ack1 = await h.ev('window.__teleop.ackCount()');
    const st1 = await h.ev('window.__teleop.stateCount()');
    if (s.panel.mappingOpen) fail(result, 'mapping-suppression C: Back left the editor open', s.panel);
    if (s.hands.right.engaged) {
      fail(result, 'mapping-suppression C: engaged after exit while held', s.hands.right);
    }
    sup.exits.push({ route: 'back', mappingOpen: !!s.panel.mappingOpen,
      engaged: !!s.hands.right.engaged,
      acksSame: ack1 === ack0, statesSame: st1 === st0,
      appliedUnchanged: JSON.stringify(s.panel.bindings || null) === appliedBefore });
  }
  await steadyWindow('mapping_back_exit_held', { enabled: false, hold: true });
  await gripRelease();
  await sleep(200);
  {
    const seqPreFresh = (await h.readState()).sequence;
    await gripHold();
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: 'mapping-suppression C fresh press' });
    await h.settle({ minFrames: 3 });
    await moveXProvesMotion('mapping-suppression C re-engage');
    const s = await h.readState();
    // Dwell past the suite edge trim so the re-engaged tail survives it.
    await sleep(400);
    const s2 = await h.readState();
    if (!s2.hands.right.engaged) {
      fail(result, 'mapping-suppression C: re-engage did not hold', s2.hands.right);
    }
    phaseSeq(result, 'mapping_back_reengaged', seqPreFresh, s2.sequence, {});
    sup.backReengaged = { engaged: !!s2.hands.right.engaged };
    await gripRelease();
    await sleep(200);
  }

  // D. Discard loop: Control / General / Recording exits, clutch held each
  // time, zero backend traffic, applied map unchanged, no motion until
  // release + fresh press.
  for (const tab of ['Control', 'General', 'Recording']) {
    let s = await h.readState();
    if ((s.panel && s.panel.activeTab) !== 'control') {
      await h.clickRow('Control');
      await sleep(500);
    }
    await gripHold();
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: `mapping-suppression ${tab} engage` });
    await h.settle({ minFrames: 3 });
    const ackT0 = await h.ev('window.__teleop.ackCount()');
    const stT0 = await h.ev('window.__teleop.stateCount()');
    const appliedBefore = JSON.stringify((await h.readState()).panel.bindings || null);
    await openMappingIfNeeded(h);
    await h.tapMappingRow('Grip:', 1);
    await sleep(450);
    const dirtyStatus = (await h.readState()).panel.mappingStatus || null;
    await h.clickRow(tab);
    await sleep(500);
    const after = await h.readState();
    const ackT1 = await h.ev('window.__teleop.ackCount()');
    const stT1 = await h.ev('window.__teleop.stateCount()');
    const rec = { route: tab, dirtyStatus, mappingOpen: !!after.panel.mappingOpen,
      activeTab: after.panel.activeTab || null,
      engaged: !!after.hands.right.engaged,
      acksSame: ackT1 === ackT0, statesSame: stT1 === stT0,
      appliedUnchanged: JSON.stringify(after.panel.bindings || null) === appliedBefore };
    sup.exits.push(rec);
    if (after.panel.mappingOpen !== false) {
      fail(result, `mapping-suppression ${tab}: tab did not discard the draft`, rec);
    }
    if (after.hands.right.engaged) {
      fail(result, `mapping-suppression ${tab}: engaged after exit while held`, rec);
    }
    if (rec.acksSame !== true || rec.statesSame !== true) {
      fail(result, `mapping-suppression ${tab}: discard reached the backend`, rec);
    }
    if (rec.appliedUnchanged !== true) {
      fail(result, `mapping-suppression ${tab}: discard changed the applied mapping`, rec);
    }
    await steadyWindow(`mapping_${tab.toLowerCase()}_exit_held`, { enabled: false, hold: true });
    await gripRelease();
    await sleep(200);
    const seqPreFresh = (await h.readState()).sequence;
    await gripHold();
    await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
      { desc: `mapping-suppression ${tab} fresh press` });
    await h.settle({ minFrames: 3 });
    await moveXProvesMotion(`mapping-suppression ${tab} re-engage`);
    await sleep(400);
    const s2 = await h.readState();
    if (!s2.hands.right.engaged) {
      fail(result, `mapping-suppression ${tab}: re-engage did not hold`, s2.hands.right);
    }
    phaseSeq(result, `mapping_${tab.toLowerCase()}_reengaged`, seqPreFresh, s2.sequence, {});
    await gripRelease();
    await sleep(200);
    if (tab !== 'Control') {
      await h.clickRow('Control');
      await sleep(500);
    }
  }

  // E. Gripper analog + digital combo (MS-A: Grip clutch, Trigger analog,
  // A/X Open) stays neutral while the editor is open and resumes after
  // exit + fresh press. This is the scenario's single Apply: the panel
  // scheme switches to Custom first (like the matrix preamble, so the
  // draft seeds scheme=Custom), then MS-A applies exactly once.
  await h.setScheme('Custom');
  const ackBaseE = await h.ev('window.__teleop.ackCount()');
  await buildCustomMap(h, result, 'MS-A', 'grip', [
    ['trigger', 'Gripper Analog'],
    ['face_primary', 'Gripper Open'],
    ['face_secondary', 'None'],
    ['thumbstick_y', 'None'],
    ['thumbstick_x', 'None'],
  ]);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: false, primary: false, secondary: false })})`);
  await mxResetPose(h);
  await h.settle({ minFrames: 3 });
  await gripHold();
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'mapping-suppression E engage' });
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.75 })})`);
  await mxWaitResolvedTrigger(h, 0.75, 'mapping-suppression E analog synthesis');
  await h.ev(`window.__teleop.press('right', 'primary', true)`);
  await mxWaitResolvedTrigger(h, 1.0, 'mapping-suppression E digital takeover');
  await openMappingIfNeeded(h);
  await h.settle({ minFrames: 5 });
  {
    const s = await h.readState();
    if (!s.panel.mappingOpen) fail(result, 'mapping-suppression E: editor did not open', s.panel);
    if (s.hands.right.engaged) {
      fail(result, 'mapping-suppression E: still engaged with the editor open', s.hands.right);
    }
    if (Math.abs(s.hands.right.resolved.trigger - 0.5) > 1e-9) {
      fail(result, 'mapping-suppression E: analog+digital combo not neutral 0.5',
        s.hands.right.resolved);
    }
    sup.gripperNeutral = { engaged: !!s.hands.right.engaged,
      trigger: s.hands.right.resolved.trigger };
  }
  await steadyWindow('mapping_editor_gripper_neutral',
    { enabled: false, trigger: 0.5, hold: true });
  // Exit via Back with everything still held: no motion; then release +
  // fresh press resumes the analog synthesis.
  await h.backFromMapping();
  {
    const s = await h.readState();
    if (s.hands.right.engaged) {
      fail(result, 'mapping-suppression E: engaged after exit while held', s.hands.right);
    }
  }
  await h.ev(`window.__teleop.press('right', 'primary', false)`);
  await gripRelease();
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0 })})`);
  await sleep(200);
  await gripHold();
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'mapping-suppression E fresh press' });
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.75 })})`);
  await mxWaitResolvedTrigger(h, 0.75, 'mapping-suppression E analog resume');
  {
    const s = await h.readState();
    if (!s.hands.right.engaged) {
      fail(result, 'mapping-suppression E: analog did not resume after fresh press', s.hands.right);
    }
    sup.gripperResumed = { engaged: !!s.hands.right.engaged,
      trigger: s.hands.right.resolved.trigger };
  }
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, grip: false })})`);
  await gripRelease();
  await sleep(300);
  // Ack hygiene: exactly the single MS-A Apply reached the backend after
  // the Custom scheme switch (the switch itself is preset traffic, exactly
  // like the matrix preamble which measures its delta the same way).
  {
    const acksAfter = await h.ev('window.__teleop.ackCount()');
    sup.applyDelta = acksAfter - ackBaseE;
    if (sup.applyDelta !== 1) {
      fail(result, 'mapping-suppression: ack delta is not exactly the 1 Apply', sup);
    }
  }
}

const SCENARIOS = {
  browser_load: scen_browser_load,
  browser_standard: scen_browser_standard,
  browser_alternative: scen_browser_alternative,
  browser_custom_clutch: scen_browser_custom_clutch,
  browser_scheme_switch: scen_browser_scheme_switch,
  browser_invalid_fallback: scen_browser_invalid_fallback,
  browser_ui_precedence: scen_browser_ui_precedence,
  browser_gripper_precedence: scen_browser_gripper_precedence,
  browser_mapping_suppression: scen_browser_mapping_suppression,
  browser_custom_matrix: scen_browser_custom_matrix,
  browser_clutch_stress: scen_browser_clutch_stress,
  full_stack_smoke: scen_full_stack_smoke,
  b7_visual: scen_b7_visual,
  b7_testing_visual: scen_b7_testing_visual,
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

  const finish = async (code) => {
    result.durationMs = Date.now() - started;
    if (code !== 0 && cdp && opts.visualDir && !(result.visual?.entries || []).some((e) => e.name === 'failure-current')) {
      await captureFailureVisual(cdp, opts, result);
    }
    writeVisualArtifacts(opts, result);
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
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: opts.viewportWidth, height: opts.viewportHeight,
      deviceScaleFactor: 1, mobile: false,
    });
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: PRELOAD_SRC });
    if (opts.gripProbe) {
      // Runtime probe opt-in BEFORE page load: the production snapshot
      // accessor (window.__telerobotGripProbe) is exposed at component
      // init when the flag is set, while the per-poll read path honors it
      // at any time. Pre-load injection is therefore the opt-in route for
      // sweep scenarios; scenarios without this flag prove the
      // default-OFF silence (accessor absent).
      await cdp.send('Page.addScriptToEvaluateOnNewDocument',
        { source: 'window.__telerobotGripProbeEnabled = true;' });
    }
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
      await finish(1);
      return;
    }
    await cdp.evaluate(`(${TELEOP_API_SRC})()`);
    try { await cdp.evaluate('window.__teleop.connWrap()'); } catch {}
    try { await cdp.evaluate('window.__teleop.navWrap()'); } catch {}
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
    await finish(result.ok ? 0 : 1);
  } catch (e) {
    fail(result, 'driver failed: ' + (e && e.message), { stack: e && e.stack });
    if (!result.category) result.category = 'driver';
    try { await finish(1); } catch { process.exitCode = 1; }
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
