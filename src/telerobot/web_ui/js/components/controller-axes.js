/**
 * Controller Axes Component
 * Displays 3D axis arrows (X, Y, Z) on top of controllers with value labels
 * When grab button is held, shows delta values from the grab start position
 */

// GRIP ANALOG PROBE (diagnostic only, removable in one line): production
// default is SILENT (false, no logs). An explicit runtime opt-in
// (window.__telerobotGripProbeEnabled === true, evaluated at init and on
// every poll alongside this constant) enables the probe for hardware
// testers and sweep checks. When disabled, the probe tracks and emits
// nothing; the production gripAnalogValue feed still reads
// gamepad.buttons[1].value on every live poll (exactly like the trigger
// path), and the production boolean grip path (gripPressed -> resolver
// engage) is untouched either way. To remove
// the probe, delete this constant and the isGripProbeEnabled-guarded blocks
// below.
const GRIP_PROBE_ENABLED = false;

// Probe gate: the top-of-file constant OR the explicit runtime opt-in.
// Evaluated at init and on every poll so harnesses can enable the probe
// without rebuilding.
function isGripProbeEnabled() {
  try {
    if (typeof GRIP_PROBE_ENABLED !== 'undefined' && GRIP_PROBE_ENABLED === true) return true;
  } catch (_) { /* fall through to the runtime opt-in below */ }
  try {
    if (typeof window !== 'undefined' && window
      && window.__telerobotGripProbeEnabled === true) return true;
  } catch (_) { /* opt-in read must never break polling */ }
  return false;
}

/**
 * Canonical wrist-pivot mode tokens: "Off", "On".
 * Mirrors normalize_wrist_pivot_mode on the backend: True/"On"/"Full" map
 * to "On"; False/"Off"/"Roll Only"/None/missing/anything invalid maps to
 * "Off" (safe fallback). Legacy "Full" is accepted as "On" wherever a mode
 * token is read.
 * @param {*} value - raw mode value from any read edge
 * @returns {string} one of "Off", "On"
 */
function normalizeWristPivotOnOff(value) {
  if (value === true) return 'On';
  if (value === false || value === undefined || value === null) return 'Off';
  if (typeof value !== 'string') return 'Off';
  const text = value.trim();
  if (text === 'On' || text === 'Full') return 'On';
  if (text === 'Off') return 'Off';
  const lower = text.toLowerCase();
  if (lower === 'true' || lower === 'on' || lower === 'full') return 'On';
  return 'Off';
}

/**
 * Pure grab-delta helper shared by the production teleop path and the
 * B6.2 fixed-pivot A/B diagnostic, so OFF/ON semantics cannot drift.
 *
 * Convention (On/Full): currentPivot = p + R*r, referencePivot = p0 + R0*r,
 * then the existing grab-yaw transform. pivotOffset null is the exact B6.1
 * baseline path with no pivot math at all.
 *
 * @param {object} args - {position, quaternion, grabStartPosition,
 *   grabStartQuaternion, grabYawQuaternion, pivotOffset}
 * @param {Array<number>|null} args.pivotOffset - validated [x,y,z] metres or null
 * @returns {Array<number>} [x, y, z] grab-relative delta in metres
 */
/**
 * B7 Phase A: binding-resolver lookup shared by the component below.
 *
 * All scheme logic lives in js/bindings.js (loaded before this file). This
 * accessor intentionally tolerates its absence: older Node vm harnesses that
 * load only this file take the legacy pass-through path (grip latch +
 * raw trigger/joystickX), which is exactly the Standard behavior, so they
 * keep passing unmodified. Browser production always has bindings.js.
 */
function _telerobotBindingsApi() {
  try {
    if (typeof TelerobotBindings !== 'undefined' && TelerobotBindings) return TelerobotBindings;
  } catch (_) { /* fall through */ }
  try {
    if (typeof window !== 'undefined' && window && window.TelerobotBindings) return window.TelerobotBindings;
  } catch (_) { /* fall through */ }
  try {
    if (typeof globalThis !== 'undefined' && globalThis && globalThis.TelerobotBindings) {
      return globalThis.TelerobotBindings;
    }
  } catch (_) { /* fall through */ }
  return null;
}

function computeGrabDelta(args) {
  const position = args.position;
  const quaternion = args.quaternion;
  const grabStartPosition = args.grabStartPosition;
  const grabStartQuaternion = args.grabStartQuaternion;
  const grabYawQuaternion = args.grabYawQuaternion;
  let pivotOffset = args.pivotOffset;
  let pivotNumbers = null;
  if (pivotOffset) {
    // Producer-side validation already nulls malformed records, but the
    // helper is also called directly: coerce here so NaN/Inf/wrong-shape can
    // never enter the pivot math and instead take the baseline path.
    const check = [pivotOffset[0], pivotOffset[1], pivotOffset[2]].map(Number);
    if (pivotOffset.length === 3 && check.every(Number.isFinite)) pivotNumbers = check;
    else pivotOffset = null;
  }
  let deltaWorld;
  if (pivotOffset) {
    // Use the validated numeric triple so a malformed-but-truthy record can
    // never reach the vector math.
    const offsetVec = new THREE.Vector3(pivotNumbers[0], pivotNumbers[1], pivotNumbers[2]);
    const currentPivot = new THREE.Vector3(position.x, position.y, position.z)
      .add(offsetVec.clone().applyQuaternion(quaternion));
    const referenceQuaternion = (grabStartQuaternion && typeof grabStartQuaternion.clone === 'function')
      ? grabStartQuaternion
      : quaternion;
    const referencePivot = new THREE.Vector3(
      grabStartPosition.x, grabStartPosition.y, grabStartPosition.z
    ).add(offsetVec.clone().applyQuaternion(referenceQuaternion));
    deltaWorld = currentPivot.sub(referencePivot);
  } else {
    deltaWorld = new THREE.Vector3(
      position.x - grabStartPosition.x,
      position.y - grabStartPosition.y,
      position.z - grabStartPosition.z
    );
  }
  // Rotate delta into grab-relative coordinate system
  // Use inverse of grab yaw to transform world delta into grab-local delta
  const inverseGrabYaw = grabYawQuaternion.clone().invert();
  deltaWorld.applyQuaternion(inverseGrabYaw);
  return [deltaWorld.x, deltaWorld.y, deltaWorld.z];
}

AFRAME.registerComponent('controller-axes', {
  schema: {
    arrowLength: { type: 'number', default: 0.05 },
    arrowRadius: { type: 'number', default: 0.001 },
    coneLength: { type: 'number', default: 0.02 },
    coneRadius: { type: 'number', default: 0.008 },
    offset: { type: 'vec3', default: { x: 0, y: 0, z: 0 } },
    showPosition: { type: 'boolean', default: true },
    showRotation: { type: 'boolean', default: false },
    textSize: { type: 'number', default: 0.02 }
  },

  init: function() {
    // Grab state tracking
    this.isGrabbing = false;
    this.grabStartPosition = new THREE.Vector3();
    this.grabStartRotation = new THREE.Euler();
    this.grabStartQuaternion = new THREE.Quaternion();
    // B5.1-style rearm key for the browser-side pivot correction:
    // effective `On|Off + arc exclusion + hand + offset`. Compared every
    // grabbing tick; an effective-config change while grabbing re-latches
    // the reference (delta is exactly zero that frame) via the backend
    // release_teleop_input path semantics.
    this.grabPivotConfigKey = null;
    this.grabYawAngle = 0; // Y-axis rotation at grab time
    this.grabYawQuaternion = new THREE.Quaternion(); // For rotating axes to match grab direction
    // B6.2 fixed-pivot A/B diagnostic: per-grip accumulator comparing the
    // OFF (baseline) and ON (corrected pivot) hypothetical paths from the
    // same raw poses. Never touches runtime mode or robot commands.
    this.pivotAbRun = null;
    this.pivotAbRef = null;
    
    // Determine which hand this controller is
    this.hand = this.el.id === 'right-hand' ? 'right' : 'left';
    // A-Frame retains the last Object3D pose after a controller disconnects.
    // Calibration must never sample that retained pose.
    this.controllerTracked = false;
    window.telerobotHaptics?.registerController(this.hand, this);
    
    // Joystick X value (thumbstick left/right)
    this.joystickX = 0;
    // Joystick Y value (thumbstick up/down; raw axis, sign convention owned
    // by bindings.js THUMBSTICK_Y_UP_SIGN). Set alongside joystickX.
    this.joystickY = 0;

    // Additional controller inputs forwarded to Python.
    // Grip/enabled remains the sculpting control.
    // Trigger will later control the gripper.
    // A/B will later control base rotation.
    this.triggerValue = 0;
    this.buttonA = false;
    this.buttonB = false;
    // Physical grip/squeeze state (event-driven). The logical engage state
    // (this.isGrabbing) is derived from these physical inputs by the B7
    // binding resolver, never set directly by the event handlers.
    this.gripPressed = false;
    // Grip-analog feed state: gripAnalogValue mirrors the raw
    // buttons[1].value on every live poll (production resolver source,
    // always live, exactly like the trigger path). The min/max/emit
    // diagnostics (isGripProbeEnabled(): the GRIP_PROBE_ENABLED constant or
    // the window.__telerobotGripProbeEnabled runtime opt-in) stay silent by
    // default; _gripProbe tracks {min,
    // cur, max, changes, lastEmitValue, lastEmitMs} for the snapshot helper
    // below only when the probe is enabled. The production boolean path
    // (gripPressed) is never derived from these.
    this.gripAnalogValue = 0;
    this._gripProbe = { min: 1, cur: 0, max: 0, changes: 0, lastEmitValue: null, lastEmitMs: 0 };
    // Probe snapshot exposure for hardware testers (diagnostic only):
    // window.__telerobotGripProbe.<hand>() returns the read-only snapshot
    // without scraping the console. Best-effort; never breaks init.
    if (isGripProbeEnabled()) {
      try {
        if (typeof window !== 'undefined' && window) {
          window.__telerobotGripProbe = window.__telerobotGripProbe || {};
          const self = this;
          window.__telerobotGripProbe[this.hand] = function () {
            return self.getGripProbeSnapshot();
          };
        }
      } catch (_) { /* probe exposure must never break init */ }
    }
    // Debounced grip-release reconciliation streak (see pollGamepadInputs):
    // consecutive live polls reporting button 1 released while gripPressed
    // is true. Reset whenever the poll agrees or a grip event re-asserts.
    this._gripReleaseMismatchCount = 0;
    this.primaryButtonWasPressed = false;
    this.buttonsRaw = [];

    // B7 binding resolver: one instance per component. All scheme logic
    // lives in bindings.js; there are intentionally no `if scheme === ...`
    // branches in this file. Null when bindings.js is absent (older vm
    // harnesses): the sample helper then takes the legacy pass-through path.
    this.controlResolver = null;
    this._resolvedTrigger = 0;
    this._resolvedJoystickX = 0;
    // Change-key for the throttled UI-clutch diagnostic (one console.debug
    // line per state change, never per frame). Null until the first
    // gate-block or grip-engage-while-active evaluation.
    this._uiGateDiagKey = null;
    this._lastCalibrationActive = undefined;
    this._onRuntimeSettingsEvent = null;
    this._onRuntimeSettingsAckEvent = null;
    this._onControlConnectionStatus = null;

    // Right thumbstick click-hold reset.
    // Reset is intentionally moved away from the virtual trigger-click button
    // because trigger is now used for gripper control.
    this.thumbstickButtonPressed = false;
    this.thumbstickResetHoldStart = null;
    this.lastThumbstickResetTime = 0;
    this.thumbstickResetHoldMs = 1000;
    this.thumbstickResetCooldownMs = 8000;
    
    // Current delta values for WebSocket transmission
    this.currentDelta = {
      position: new THREE.Vector3(),
      rotation: new THREE.Euler()
    };
    
    // Bind event handlers
    this.onGripDown = this.onGripDown.bind(this);
    this.onGripUp = this.onGripUp.bind(this);
    this.onThumbstickMoved = this.onThumbstickMoved.bind(this);
    this.onTriggerChanged = this.onTriggerChanged.bind(this);
    this.onAButtonDown = this.onAButtonDown.bind(this);
    this.onAButtonUp = this.onAButtonUp.bind(this);
    this.onBButtonDown = this.onBButtonDown.bind(this);
    this.onBButtonUp = this.onBButtonUp.bind(this);
    this.onControllerConnected = this.onControllerConnected.bind(this);
    this.onControllerDisconnected = this.onControllerDisconnected.bind(this);
    
    // Listen for grip/squeeze button events
    this.el.addEventListener('gripdown', this.onGripDown);
    this.el.addEventListener('gripup', this.onGripUp);
    this.el.addEventListener('squeezestart', this.onGripDown);
    this.el.addEventListener('squeezeend', this.onGripUp);
    
    // Listen for thumbstick/joystick events
    this.el.addEventListener('thumbstickmoved', this.onThumbstickMoved);
    this.el.addEventListener('axismove', this.onThumbstickMoved);

    // Listen for trigger and A/B button events.
    this.el.addEventListener('triggerchanged', this.onTriggerChanged);
    this.el.addEventListener('abuttondown', this.onAButtonDown);
    this.el.addEventListener('abuttonup', this.onAButtonUp);
    // Quest exposes the left primary face button as X.  Keep the same
    // selected-controller path for A/X so calibration cannot depend on the
    // controller library choosing one event spelling.
    this.el.addEventListener('xbuttondown', this.onAButtonDown);
    this.el.addEventListener('xbuttonup', this.onAButtonUp);
    this.el.addEventListener('bbuttondown', this.onBButtonDown);
    this.el.addEventListener('bbuttonup', this.onBButtonUp);
    this.el.addEventListener('controllerconnected', this.onControllerConnected);
    this.el.addEventListener('controllerdisconnected', this.onControllerDisconnected);

    // B7 resolver wiring. Single source of truth = backend-authoritative
    // runtime settings: apply the current snapshot once (missing/unknown =>
    // Standard via the resolver default), then follow the manager's
    // runtime_settings_state / runtime_settings_ack broadcasts.
    this._ensureControlResolver();
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      if (manager && manager.runtimeSettings) {
        this._applyRuntimeSettingsToResolver(manager.runtimeSettings);
      }
    } catch (_) { /* resolver default (Standard) applies */ }
    try {
      if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        this._onRuntimeSettingsEvent = (event) => {
          this._applyRuntimeSettingsToResolver(event && event.detail);
        };
        this._onRuntimeSettingsAckEvent = (event) => {
          this._applyRuntimeSettingsToResolver(event && event.detail);
        };
        window.addEventListener('telerobot-runtime-settings', this._onRuntimeSettingsEvent);
        window.addEventListener('telerobot-runtime-settings-ack', this._onRuntimeSettingsAckEvent);
      }
    } catch (_) { /* settings follow-up is best-effort */ }
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      if (manager && typeof manager.addConnectionChangeListener === 'function') {
        // Continuity: connection loss/reconnect is a control-session
        // boundary. Release the engage latch here for every effective
        // scheme (including Standard) so a grip held through the loss can
        // never resume engaged with a pre-loss reference. Uses the
        // manager's existing connection-status listeners; neutralization
        // itself is unchanged.
        this._onControlConnectionStatus = (status) => {
          if (status !== 'connected') this._forceControlRelease('connection:' + status);
        };
        manager.addConnectionChangeListener(this._onControlConnectionStatus);
      }
    } catch (_) { /* continuity release is best-effort */ }

    this.createAxes();
    this.tick = AFRAME.utils.throttleTick(this.tick, 16, this); // ~60fps for smooth rotation
  },

  _ensureControlResolver: function() {
    if (this.controlResolver) return this.controlResolver;
    let api = null;
    try {
      api = _telerobotBindingsApi();
    } catch (_) {
      api = null;
    }
    if (!api || typeof api.createResolver !== 'function') return null;
    try {
      this.controlResolver = api.createResolver();
    } catch (_) {
      this.controlResolver = null;
    }
    return this.controlResolver;
  },

  _applyRuntimeSettingsToResolver: function(settings) {
    const resolver = this._ensureControlResolver();
    if (!resolver) return { changed: false, forcedRelease: false };
    let result = { changed: false, forcedRelease: false };
    try {
      result = resolver.setConfig({
        scheme: settings && settings.control_scheme,
        bindings: settings && settings.control_bindings,
        gripper_trigger_mode: settings && settings.gripper_trigger_mode,
      });
    } catch (_) {
      result = { changed: false, forcedRelease: false };
    }
    // Effective mapping change (any scheme, including fallback changes):
    // the resolver performed the forced logical release itself. Run the
    // logical falling-edge handler now, before the next packet is built, so
    // isGrabbing/pivot state cannot leak across the mapping boundary.
    if (result && result.forcedRelease) {
      try {
        this._onEngageFalling();
      } catch (_) { /* release must never break settings apply */ }
    }
    // A stranded UI interaction must not survive an effective mapping
    // change: the change already force-released and re-armed the
    // requireFreshEngage latch (bindings.js setConfig), so draining here is
    // safe — no engage input can fire without a fresh release + press, and
    // grip-engage never shared the trigger the UI press used. The drain is
    // lease-gated (same aggregate/sibling-aware trigger-down check as
    // _reconcileStrandedUiInteractions): a genuinely held UI press keeps the
    // sets and the manager-side gripper pin (trigger=0.5), which would
    // otherwise be dropped while the raw trigger is still held. The poll
    // lease drains the preserved sets after release.
    if (result && result.changed) {
      try {
        const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
        if (manager) {
          const triggerDown = this._uiLeaseAnyTriggerDown();
          if (!triggerDown && typeof manager.reconcileUiInteractions === 'function') {
            manager.reconcileUiInteractions(false);
          } else if (!triggerDown && typeof manager.clearUiButtonInteractions === 'function') {
            manager.clearUiButtonInteractions();
          }
        }
      } catch (_) { /* clearing must never break settings apply */ }
    }
    return result;
  },

  _resetPhysicalInputsToNeutral: function() {
    // Stale-input safety: reset EVERY physical input to raw zero (finger-off).
    // Raw 0 is NOT the 0.5 hold-neutral wire value: for a single analog
    // holder the sanitized raw value passes straight to the wire, so raw 0
    // is a full-scale direction command (half-press 0.5 is hold-neutral).
    // gripPressed
    // is event-driven (with a debounced button-1 live-poll reconciliation in
    // pollGamepadInputs below), the stick axes are event-only, while trigger
    // / grip-analog / face buttons / stick-click are polled; any of them can
    // otherwise stay frozen at a held value after a controller loss and keep
    // the resolver engaged indefinitely. The next sample then observes the
    // falling edge normally.
    this.gripPressed = false;
    this._gripReleaseMismatchCount = 0;
    this.gripAnalogValue = 0;
    this.triggerValue = 0;
    this.buttonA = false;
    this.buttonB = false;
    this.joystickX = 0;
    this.joystickY = 0;
    this.thumbstickButtonPressed = false;
  },

  _forceControlRelease: function(reason) {
    // Continuity helper for calibration deactivation / connection loss /
    // AR-loss / controller disconnect. The release is universal across
    // effective schemes (including Standard): a grip held through the
    // boundary must never resume engaged with a pre-loss reference. The
    // resolver re-arms its fresh-engage latch, so the next packet is
    // enabled=false until a fresh press.
    try {
      const resolver = this._ensureControlResolver();
      if (!resolver) return false;
      const fell = resolver.forceRelease(reason);
      if (fell) this._onEngageFalling();
      return fell;
    } catch (_) {
      return false;
    }
  },

  _sampleControlBindings: function() {
    const resolver = this._ensureControlResolver();
    if (!resolver) {
      // Legacy pass-through (bindings.js absent): exact pre-B7 Standard
      // behavior for older vm harnesses.
      this._resolvedTrigger = this.triggerValue;
      this._resolvedJoystickX = this.joystickX;
      return { enabled: this.isGrabbing, engageRising: false, engageFalling: false };
    }
    // UI-interaction engage gate (non-Standard, non-grip engage inputs): a
    // Quest UI button is clicked by pressing the trigger, and panels are
    // dragged with triggerdown, either of which would otherwise cross the
    // engage threshold of a remapped engage input (trigger/face/stick) while
    // the operator works the UI. While an interaction is active (the union
    // of the vr-button and panel-grab sets) AND the effective scheme is not
    // Standard AND the effective engage input is not grip, the resolver is
    // force-released and no rising edge is applied for this evaluation, so
    // the hand transmits enabled=false. Ending the interaction resumes
    // normal sampling under the existing requireFreshEngage latch (a fresh
    // release + press is required).
    // Grip-engage is NEVER suppressed in any scheme: the grip input is
    // physically disjoint from the trigger the UI press uses, so a stranded
    // interaction entry (dropped triggerchanged / intersected-cleared event)
    // must not kill the Alternative/Custom grip clutch. Standard is
    // deliberately exempt as before: its exact B6.3 behavior (grip engage
    // unaffected by UI interactions; trigger neutralization handled
    // manager-side) is frozen by the parity golden and the s10d scenario. A
    // universal gate was attempted and rejected: it force-released a
    // grip-engaged Standard hand during UI interactions (s10d failure).
    // Stranded entries additionally self-heal via the poll-based lease
    // (_reconcileStrandedUiInteractions, called from pollGamepadInputs every
    // tick): the sets drain as soon as the physical trigger is released.
    let uiButtonActive = false;
    let uiButtonCount = 0;
    let uiGrabCount = 0;
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      if (manager && typeof manager.hasActiveUiButtonInteraction === 'function') {
        uiButtonActive = manager.hasActiveUiButtonInteraction() === true;
      } else if (manager && (manager._uiButtonInteractions || manager._uiGrabInteractions)) {
        const buttons = manager._uiButtonInteractions;
        const grabs = manager._uiGrabInteractions;
        uiButtonActive = (buttons && buttons.size > 0) || (grabs && grabs.size > 0);
      }
      try {
        if (manager && manager._uiButtonInteractions
          && typeof manager._uiButtonInteractions.size === 'number') {
          uiButtonCount = manager._uiButtonInteractions.size;
        }
        if (manager && manager._uiGrabInteractions
          && typeof manager._uiGrabInteractions.size === 'number') {
          uiGrabCount = manager._uiGrabInteractions.size;
        }
      } catch (_) { /* counts are diagnostic-only */ }
    } catch (_) {
      uiButtonActive = false;
    }
    // Mapping-editor suspension: while the Custom Controller Mapping
    // sub-page is open, robot teleoperation is suspended for EVERY scheme
    // (including Standard) and EVERY engage input (including grip) — unlike
    // the UI-interaction gate above, there are no exemptions: the operator
    // is editing the mapping, not driving. Keyed on the manager-owned
    // mappingEditorActive flag (set by the panel entry/exit hooks), i.e. on
    // the editor being open rather than on the draft, so a connection
    // change with the editor open keeps the suspension.
    let editorBlocked = false;
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      editorBlocked = !!(manager && manager.mappingEditorActive === true);
    } catch (_) {
      editorBlocked = false;
    }
    let effectiveScheme = null;
    try {
      if (typeof resolver.getEffectiveConfig === 'function') {
        const config = resolver.getEffectiveConfig();
        effectiveScheme = config ? config.scheme : null;
      }
    } catch (_) {
      effectiveScheme = null;
    }
    // Effective engage input without branching on scheme names (bindings.js
    // getEngageInputId documents exactly this use). Missing API (older
    // harnesses) reads null and keeps the pre-fix suppression behavior.
    let engageInputId = null;
    try {
      if (typeof resolver.getEngageInputId === 'function') {
        engageInputId = resolver.getEngageInputId();
      }
    } catch (_) {
      engageInputId = null;
    }
    const uiClutchBlocked = uiButtonActive && effectiveScheme !== 'Standard' && engageInputId !== 'grip';
    // The editor suspension shares the force-release/enabled=false/
    // falling-edge path below (existing release/rearm/suppression
    // machinery, no parallel state machine) but drops the Standard/grip
    // exemptions: every clutch is suspended while the editor is open.
    const editorSuspended = editorBlocked === true;
    let out = null;
    try {
      // grip stays a strict boolean (Clutch/engage + Standard semantics
      // untouched); gripAnalog carries the squeeze value (Meta Quest
      // Grip/squeeze confirmed analog 0.0-1.0) for the gripper_analog
      // holder. Exactly like the trigger path, the raw numeric value is
      // passed through uncoerced (the resolver applies the same sanitizer
      // band/malformed handling as trigger) and defaults to neutral 0 when
      // absent (no gamepad ever polled); it is never boolean-coerced.
      var gripAnalogValue = (typeof this.gripAnalogValue === 'number')
        ? this.gripAnalogValue : 0;
      out = resolver.sample({
        grip: !!this.gripPressed,
        gripAnalog: gripAnalogValue,
        trigger: this.triggerValue,
        buttonA: !!this.buttonA,
        buttonB: !!this.buttonB,
        joystickX: this.joystickX,
        joystickY: this.joystickY,
      });
    } catch (_) {
      // Never reuse a stale resolved output on the exception path: fall
      // back to neutral gripper/roll so the next packet cannot repeat a
      // pre-exception command.
      this._resolvedTrigger = 0.5;
      this._resolvedJoystickX = 0;
      return { enabled: this.isGrabbing, engageRising: false, engageFalling: false };
    }
    if (uiClutchBlocked || editorSuspended) {
      // Force-release first: this clears a held engage and (re)arms the
      // requireFreshEngage latch, so ending the interaction (or closing the
      // editor) resumes normal behavior only after a fresh release + press.
      try {
        resolver.forceRelease(editorSuspended ? 'mapping-editor-open' : 'ui-button-interaction');
      } catch (_) { /* release must never break sampling */ }
      const hadFalling = out.engageFalling === true;
      out.engageRising = false;
      out.enabled = false;
      // fell (the forced release above) needs no handler call on its own:
      // it only undoes a same-evaluation engage the component never
      // latched. A handler call happens exactly when the component was
      // engaged or the sample itself fell.
      if (hadFalling || this.isGrabbing) {
        try {
          this._onEngageFalling();
        } catch (_) { /* release must never break sampling */ }
        out.engageFalling = true;
      }
      if (editorSuspended) {
        // Editor suspension pins the gripper/roll output neutral (hold
        // 0.5 / zero roll) regardless of the resolver synthesis: Grip,
        // Trigger, A/X, B/Y and thumbstick motion must produce zero robot
        // control output while the editor is open. (The UI-interaction path
        // keeps the resolver values in the update args with manager-side
        // neutralization; the editor path pins at the source so both the
        // update args and the stored/wire state read neutral.)
        this._resolvedTrigger = 0.5;
        this._resolvedJoystickX = 0;
      } else {
        this._resolvedTrigger = out.trigger;
        this._resolvedJoystickX = out.joystickX;
      }
      this._logUiClutchDiag({
        blocked: true,
        uiButtonActive, uiButtonCount, uiGrabCount,
        effectiveScheme, engageInputId,
        grip: !!this.gripPressed, trigger: this.triggerValue,
        buttonA: !!this.buttonA, buttonB: !!this.buttonB,
        joystickX: this.joystickX, joystickY: this.joystickY,
        enabled: out.enabled === true, engageRising: false,
        resolver,
      });
      return out;
    }
    // Resolver edges are the ONLY callers of the logical engage handlers.
    if (out.engageRising) {
      try {
        this._onEngageRising();
      } catch (_) { /* latch must never break sampling */ }
    }
    if (out.engageFalling) {
      try {
        this._onEngageFalling();
      } catch (_) { /* release must never break sampling */ }
    }
    this._resolvedTrigger = out.trigger;
    this._resolvedJoystickX = out.joystickX;
    // Grip-engage success while a UI interaction is (possibly stranded but
    // still reporting) active: proves the grip scoping above. Logged on
    // state change only, so the next hardware run shows the previously fatal
    // signature (engageInput=grip, grip=true, uiButtonActive=true,
    // scheme=Alternative) resolving to enabled=true instead of enabled=false.
    if (uiButtonActive && engageInputId === 'grip' && out.enabled === true) {
      this._logUiClutchDiag({
        blocked: false,
        uiButtonActive, uiButtonCount, uiGrabCount,
        effectiveScheme, engageInputId,
        grip: !!this.gripPressed, trigger: this.triggerValue,
        buttonA: !!this.buttonA, buttonB: !!this.buttonB,
        joystickX: this.joystickX, joystickY: this.joystickY,
        enabled: true, engageRising: out.engageRising === true,
        resolver,
      });
    }
    return out;
  },

  _logUiClutchDiag: function(info) {
    // Throttled one-line diagnostic for the UI-clutch gate: emits at most
    // one console.debug line per distinct state (blocked evaluations and
    // grip-engage-while-active evaluations only; never per frame).
    try {
      const round2 = (v) => (typeof v === 'number' && Number.isFinite(v)
        ? Math.round(v * 100) / 100 : v);
      let freshEngage = 'n/a';
      try {
        const resolver = info && info.resolver;
        if (resolver && typeof resolver.isFreshEngageRequired === 'function') {
          freshEngage = resolver.isFreshEngageRequired() === true;
        }
      } catch (_) { /* latch read is diagnostic-only */ }
      const key = [
        info.blocked ? 1 : 0, info.uiButtonActive ? 1 : 0,
        info.uiButtonCount, info.uiGrabCount,
        info.effectiveScheme, info.engageInputId,
        info.grip ? 1 : 0, round2(info.trigger),
        info.buttonA ? 1 : 0, info.buttonB ? 1 : 0,
        round2(info.joystickX), round2(info.joystickY),
        info.enabled ? 1 : 0, info.engageRising ? 1 : 0, freshEngage,
      ].join('|');
      if (key === this._uiGateDiagKey) return;
      this._uiGateDiagKey = key;
      if (typeof console !== 'undefined' && typeof console.debug === 'function') {
        console.debug('[telerobot][ui-clutch] blocked=' + info.blocked
          + ' uiActive=' + info.uiButtonActive
          + ' uiButtons=' + info.uiButtonCount + ' uiGrabs=' + info.uiGrabCount
          + ' scheme=' + info.effectiveScheme + ' engageInput=' + info.engageInputId
          + ' grip=' + !!info.grip + ' trigger=' + round2(info.trigger)
          + ' faceA=' + !!info.buttonA + ' faceB=' + !!info.buttonB
          + ' stickX=' + round2(info.joystickX) + ' stickY=' + round2(info.joystickY)
          + ' enabled=' + !!info.enabled + ' rising=' + !!info.engageRising
          + ' freshEngage=' + freshEngage);
      }
    } catch (_) { /* diagnostics must never break sampling */ }
  },

  // Poll-based interaction lease: reports whether ANY controller trigger is
  // currently held (above the 0.1 UI release threshold shared with
  // vr-button.js UI_TRIGGER_RELEASE_THRESHOLD). The sibling hand is read
  // best-effort through the scene so one hand's tick cannot drain a genuine
  // drag the other hand still holds; when the sibling is unreachable (older
  // harnesses) the own trigger alone decides.
  _uiLeaseAnyTriggerDown: function() {
    if (this.triggerValue > 0.1) return true;
    try {
      const scene = this.el && this.el.sceneEl;
      const otherId = this.hand === 'right' ? 'left-hand' : 'right-hand';
      const otherEl = (scene && typeof scene.querySelector === 'function')
        ? scene.querySelector('#' + otherId) : null;
      const other = (otherEl && otherEl.components)
        ? otherEl.components['controller-axes'] : null;
      if (other && other !== this && typeof other.triggerValue === 'number'
        && other.triggerValue > 0.1) return true;
    } catch (_) { /* sibling read is best-effort */ }
    return false;
  },

  _reconcileStrandedUiInteractions: function() {
    // Drains stranded UI-interaction entries once the physical trigger is
    // released. Called from the poll loop every tick; the manager only
    // clears when triggerDown is falsy, so a genuinely held UI press or
    // panel drag is never cut.
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      if (!manager || typeof manager.reconcileUiInteractions !== 'function') return false;
      return manager.reconcileUiInteractions(this._uiLeaseAnyTriggerDown()) === true;
    } catch (_) {
      return false;
    }
  },

  onThumbstickMoved: function(evt) {
    // Thumbstick left/right.
    if (evt.detail && typeof evt.detail.x === 'number') {
      this.joystickX = evt.detail.x;
      if (typeof evt.detail.y === 'number') this.joystickY = evt.detail.y;
    } else if (evt.detail && evt.detail.axis && evt.detail.axis.length >= 2) {
      // axismove event format: axis[0] = x, axis[1] = y (raw WebXR gamepad
      // axes; the Y sign convention is owned by bindings.js).
      this.joystickX = evt.detail.axis[0];
      this.joystickY = evt.detail.axis[1];
    }
    // Re-sample so a remapped engage/digital direction reacts without
    // waiting for the next tick.
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  onTriggerChanged: function(evt) {
    if (evt.detail && typeof evt.detail.value === 'number') {
      this.triggerValue = evt.detail.value;
    }
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  onAButtonDown: function() {
    this.buttonA = true;
    // A (right) / X (left) is the WebXR primary face button. During the
    // calibration suspension it is consumed by the wizard only; the manager
    // deliberately suppresses ordinary controller packets and robot actions.
    if (typeof window.webSocketManager?.handleWristPivotPrimaryButton === 'function') {
      window.webSocketManager.handleWristPivotPrimaryButton(this.hand, this.getCurrentLiveWorldPose());
    }
    this.primaryButtonWasPressed = true;
    if (typeof window.webSocketManager?.setWristPivotPrimaryButtonState === 'function') {
      window.webSocketManager.setWristPivotPrimaryButtonState(this.hand, true);
    }
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  onAButtonUp: function() {
    this.buttonA = false;
    this.primaryButtonWasPressed = false;
    if (typeof window.webSocketManager?.setWristPivotPrimaryButtonState === 'function') {
      window.webSocketManager.setWristPivotPrimaryButtonState(this.hand, false);
    }
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  onBButtonDown: function() {
    this.buttonB = true;
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  onBButtonUp: function() {
    this.buttonB = false;
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  onControllerConnected: function() {
    this.controllerTracked = true;
  },

  onControllerDisconnected: function() {
    this.controllerTracked = false;
    // Stale-input safety: clear every physical input FIRST so the next
    // sample emits the falling edge even for a still-held grip. Continuity:
    // a disappearing controller additionally releases the engage latch
    // immediately (all schemes).
    try {
      this._resetPhysicalInputsToNeutral();
    } catch (_) { /* reset must never break disconnect handling */ }
    try {
      this._forceControlRelease('controller-disconnected');
    } catch (_) { /* release must never break disconnect handling */ }
    // A lost controller mid-press must not leave UI-interaction suppression
    // latched while the socket stays alive: the press that opened the
    // interaction is gone, so clear the set (same place tracking and
    // calibration state are cleared above/below).
    try {
      if (typeof window.webSocketManager?.clearUiButtonInteractions === 'function') {
        window.webSocketManager.clearUiButtonInteractions();
      }
    } catch (_) { /* clearing must never break disconnect handling */ }
    if (typeof window.webSocketManager?.setWristPivotPrimaryButtonState === 'function') {
      window.webSocketManager.setWristPivotPrimaryButtonState(this.hand, false);
    }
    if (typeof window.webSocketManager?.abortWristPivotCapture === 'function') {
      window.webSocketManager.abortWristPivotCapture(this.hand, 'controller disconnected');
    }
  },

  getActiveXRSession: function() {
    const xr = this.el.sceneEl?.renderer?.xr;
    if (!xr || typeof xr.getSession !== 'function') return null;
    return xr.getSession() || null;
  },

  hasXRSessionSource: function() {
    return !!this.getActiveXRSession();
  },

  getControllerInputSource: function() {
    const session = this.getActiveXRSession();
    if (session) {
      const sources = Array.from(session.inputSources || []);
      return sources.find((source) => source && source.handedness === this.hand) || null;
    }

    // Before an XR session is exposed by the renderer, A-Frame controller
    // components may already hold the current XRInputSource.  Honour its
    // handedness so the left/right haptics and pose cannot cross wires.
    const preferredComponents = [
      'tracked-controls',
      'oculus-touch-controls',
      'meta-touch-controls',
      'laser-controls'
    ];
    for (const name of preferredComponents) {
      const component = this.el.components && this.el.components[name];
      if (!component) continue;
      const candidates = [component.inputSource, component.controller];
      for (const candidate of candidates) {
        if (!candidate || candidate.handedness && candidate.handedness !== this.hand) continue;
        if (candidate.gamepad || candidate.targetRaySpace || candidate.gripSpace) return candidate;
      }
    }
    return null;
  },

  getControllerGamepad: function() {
    // During an active WebXR session, inputSources is authoritative.  The
    // older A-Frame component cache can outlive a source replacement or point
    // at the opposite hand, which was the physical Quest haptics failure.
    if (this.hasXRSessionSource()) {
      const source = this.getControllerInputSource();
      return source && source.gamepad ? source.gamepad : null;
    }

    const inputSource = this.getControllerInputSource();
    if (inputSource && inputSource.gamepad) return inputSource.gamepad;

    // Different A-Frame controller components expose the underlying WebXR
    // gamepad in slightly different places. Try several known locations.
    const preferredComponents = [
      'tracked-controls',
      'oculus-touch-controls',
      'meta-touch-controls',
      'laser-controls'
    ];

    for (const name of preferredComponents) {
      const component = this.el.components && this.el.components[name];
      if (!component) continue;

      const hand = component.data?.hand || component.hand || component.controller?.handedness;
      if (hand && hand !== this.hand) continue;

      if (component.controller && component.controller.gamepad) {
        return component.controller.gamepad;
      }

      if (component.gamepad) {
        return component.gamepad;
      }
    }

    // Fallback: scan all components for controller.gamepad.
    if (this.el.components) {
      for (const name of Object.keys(this.el.components)) {
        const component = this.el.components[name];

        const hand = component?.data?.hand || component?.hand || component?.controller?.handedness;
        if (hand && hand !== this.hand) continue;

        if (component && component.controller && component.controller.gamepad) {
          return component.controller.gamepad;
        }

        if (component && component.gamepad) {
          return component.gamepad;
        }
      }
    }

    return null;
  },

  getCurrentXRTrackingPose: function(source) {
    // inputSources can retain a selected controller while its pose is absent.
    // The current XRFrame is therefore the authoritative press-time tracking
    // read, not the controller Object3D retained by A-Frame.
    const frame = this.el.sceneEl?.frame;
    const xr = this.el.sceneEl?.renderer?.xr;
    const getReferenceSpace = xr && xr.getReferenceSpace;
    const space = source && (source.gripSpace || source.targetRaySpace);
    if (!frame || typeof frame.getPose !== 'function'
      || typeof getReferenceSpace !== 'function' || !space) return null;
    let referenceSpace;
    try {
      referenceSpace = getReferenceSpace.call(xr);
      if (!referenceSpace) return null;
      return frame.getPose(space, referenceSpace);
    } catch (_) {
      return null;
    }
  },

  hasCurrentXRTrackingPose: function(source) {
    return this.getCurrentXRTrackingPose(source) !== null;
  },

  _sceneWorldPoseFromXRFrame: function(xrPose) {
    const transform = xrPose?.transform;
    if (!transform || !transform.position || !transform.orientation
      || typeof THREE?.Vector3 !== 'function' || typeof THREE?.Quaternion !== 'function') return null;
    const position = new THREE.Vector3(
      Number(transform.position.x), Number(transform.position.y), Number(transform.position.z)
    );
    const quaternion = new THREE.Quaternion(
      Number(transform.orientation.x), Number(transform.orientation.y),
      Number(transform.orientation.z), Number(transform.orientation.w)
    );
    if (![position.x, position.y, position.z, quaternion.x, quaternion.y, quaternion.z, quaternion.w].every(Number.isFinite)) return null;

    // WebXR returns a grip pose in the renderer's reference space. The HOME
    // guide is a direct scene child, so explicitly convert that reference-space
    // pose through the scene root into scene/world coordinates before passing
    // it to the manager. In this scene the root is normally identity, but the
    // conversion remains correct if A-Frame applies a non-identity root pose.
    const sceneObject = this.el.sceneEl?.object3D;
    if (sceneObject && typeof sceneObject.localToWorld === 'function') {
      sceneObject.localToWorld(position);
    } else if (sceneObject?.matrixWorld && typeof position.applyMatrix4 === 'function') {
      position.applyMatrix4(sceneObject.matrixWorld);
    }
    if (sceneObject && typeof sceneObject.getWorldQuaternion === 'function') {
      const sceneQuaternion = new THREE.Quaternion();
      sceneObject.getWorldQuaternion(sceneQuaternion);
      if (typeof quaternion.premultiply === 'function') quaternion.premultiply(sceneQuaternion);
      else if (typeof quaternion.multiplyQuaternions === 'function') quaternion.multiplyQuaternions(sceneQuaternion, quaternion);
    }
    return { position, quaternion };
  },

  getCurrentLiveWorldPose: function() {
    const rawTrackedPose = this.getRawTrackedPose();
    if (!rawTrackedPose) return null;
    let currentWorldPose = null;
    if (this.hasXRSessionSource()) {
      const source = this.getControllerInputSource();
      const xrPose = source ? this.getCurrentXRTrackingPose(source) : null;
      if (!xrPose) return null;
      currentWorldPose = this._sceneWorldPoseFromXRFrame(xrPose);
      if (!currentWorldPose) return null;
    } else {
      currentWorldPose = this.getWorldTrackedPose(rawTrackedPose);
    }
    return {
      position: [currentWorldPose.position.x, currentWorldPose.position.y, currentWorldPose.position.z],
      rotation: [currentWorldPose.quaternion.x, currentWorldPose.quaternion.y,
        currentWorldPose.quaternion.z, currentWorldPose.quaternion.w],
      capturedAt: performance.now()
    };
  },

  pollGamepadInputs: function() {
    const gamepad = this.getControllerGamepad();

    if (!gamepad || !gamepad.buttons) {
      // No gamepad available: reset the polled fields AND the event-driven
      // axis fields to raw zero (finger-off) instead of early-returning with
      // stale values,
      // so a held value cannot keep the resolver engaged after controller
      // loss. (Grip clears immediately here and on disconnect; the debounced
      // button-1 reconciliation below only runs against a live gamepad.)
      this.triggerValue = 0;
      this.buttonA = false;
      this.buttonB = false;
      this.joystickX = 0;
      this.joystickY = 0;
      this.thumbstickButtonPressed = false;
      this.gripPressed = false;
      this._gripReleaseMismatchCount = 0;
      // The resolver's gripAnalog source always resets to raw 0 (finger-off,
      // not the 0.5 hold-neutral wire value) here;
      // only the probe diagnostics stay gated below.
      this.gripAnalogValue = 0;
      if (isGripProbeEnabled()) {
        this._updateGripProbe(0);
      }
      // No live trigger anywhere on this hand: a stranded UI entry cannot be
      // a genuine held press, so let the lease drain it (the disconnect
      // handler clears explicitly too; this covers event loss with the
      // socket and tracking alive).
      try {
        this._reconcileStrandedUiInteractions();
      } catch (_) { /* lease must never break polling */ }
      return;
    }

    const buttons = gamepad.buttons;

    // Store raw button state temporarily so Python logs can reveal the
    // exact Quest button indices. This is useful for verifying A/B mapping.
    this.buttonsRaw = Array.from(buttons).map((button) => ({
      pressed: !!button.pressed,
      touched: !!button.touched,
      value: typeof button.value === 'number' ? button.value : 0
    }));

    const getButtonValue = (index) => {
      const button = buttons[index];
      if (!button) return 0;
      if (typeof button.value === 'number') return button.value;
      return button.pressed ? 1 : 0;
    };

    const getButtonPressed = (index) => {
      const button = buttons[index];
      if (!button) return false;
      return !!button.pressed || getButtonValue(index) > 0.5;
    };

    // Common WebXR / Oculus Touch mapping:
    // 0 = trigger, 1 = grip, 3 = thumbstick, 4 = A/X, 5 = B/Y
    this.triggerValue = getButtonValue(0);

    // Grip-analog feed (production, always live): gripAnalogValue doubles
    // as the resolver's gripAnalog source (passed uncoerced in
    // _sampleControlBindings; the resolver reads it only when grip holds
    // gripper_analog). It is read unconditionally on every live poll,
    // exactly like the trigger path above, so the source never starves
    // while the probe stays silent. Only the min/max/emit diagnostics stay
    // gated by isGripProbeEnabled(); the production engage path keeps using
    // only the boolean gripPressed.
    let gripAnalog = 0;
    try {
      gripAnalog = getButtonValue(1);
    } catch (_) {
      gripAnalog = 0;
    }
    if (typeof gripAnalog !== 'number' || !Number.isFinite(gripAnalog)) gripAnalog = 0;
    this.gripAnalogValue = gripAnalog;
    if (isGripProbeEnabled()) {
      this._updateGripProbe(gripAnalog);
    }

    // Right controller usually maps 4/5 to A/B.
    // Left controller usually maps 4/5 to X/Y, but we still expose them as
    // buttonA/buttonB because the backend currently uses the right hand.
    const primaryPressed = getButtonPressed(4);
    this.buttonA = primaryPressed;
    this.buttonB = getButtonPressed(5);

    if (primaryPressed && !this.primaryButtonWasPressed
      && typeof window.webSocketManager?.handleWristPivotPrimaryButton === 'function') {
      window.webSocketManager.handleWristPivotPrimaryButton(this.hand, this.getCurrentLiveWorldPose());
    }
    if (typeof window.webSocketManager?.setWristPivotPrimaryButtonState === 'function') {
      window.webSocketManager.setWristPivotPrimaryButtonState(this.hand, primaryPressed);
    }
    this.primaryButtonWasPressed = primaryPressed;

    // Common WebXR mapping: index 3 = thumbstick click.
    this.thumbstickButtonPressed = getButtonPressed(3);

    // Debounced grip-release reconciliation: grip is event-only, so a single
    // dropped gripup/squeezeend with a live gamepad would otherwise leave
    // gripPressed=true (stuck engage) until disconnect. Button 1 is the
    // documented grip/squeeze button. While it reports pressed the event
    // state is trusted outright; while it reports released against a pressed
    // event state, clear gripPressed after 5 consecutive disagreeing polls
    // (~5 polls at the 16 ms cadence). Any agreeing poll resets the streak.
    // Never clears while button 1 reports pressed. Cheap: one boolean read
    // plus one numeric counter; numeric-safe via the finite-counter guard.
    // The next _sampleControlBindings then emits the falling edge normally.
    var gripPolledPressed = false;
    try {
      gripPolledPressed = getButtonPressed(1);
    } catch (_) {
      gripPolledPressed = false;
    }
    if (gripPolledPressed) {
      this._gripReleaseMismatchCount = 0;
    } else if (this.gripPressed) {
      var streak = this._gripReleaseMismatchCount;
      if (typeof streak !== 'number' || !Number.isFinite(streak)) streak = 0;
      streak += 1;
      if (streak >= 5) {
        this.gripPressed = false;
        this._gripReleaseMismatchCount = 0;
      } else {
        this._gripReleaseMismatchCount = streak;
      }
    } else {
      this._gripReleaseMismatchCount = 0;
    }
    // Poll-based interaction lease (every live tick): when the physical
    // trigger is released the manager drains event-stranded UI entries so a
    // later grip engage cannot be suppressed by a ghost interaction. While
    // the trigger is held the manager call is a no-op and genuine UI
    // presses / panel drags keep their suppression.
    try {
      this._reconcileStrandedUiInteractions();
    } catch (_) { /* lease must never break polling */ }
  },

  _updateGripProbe: function(value) {
    // Change-keyed diagnostic emission for the grip-analog probe: at most
    // one console.debug line per meaningful change (epsilon ~0.02) or a
    // 1 Hz heartbeat while held static — never per frame. All probe work
    // is wrapped so it can never break polling.
    try {
      let probe = this._gripProbe;
      if (!probe) {
        probe = { min: value, cur: value, max: value, changes: 0, lastEmitValue: null, lastEmitMs: 0 };
        this._gripProbe = probe;
      }
      probe.cur = value;
      if (value < probe.min) probe.min = value;
      if (value > probe.max) probe.max = value;
      const EPS = 0.02;
      let now = 0;
      try {
        now = (typeof performance !== 'undefined' && typeof performance.now === 'function')
          ? performance.now() : Date.now();
      } catch (_) {
        now = 0;
      }
      const last = probe.lastEmitValue;
      const changed = (last === null) || (Math.abs(value - last) >= EPS);
      const lastMs = (typeof probe.lastEmitMs === 'number') ? probe.lastEmitMs : 0;
      const heartbeat = (now - lastMs) >= 1000;
      if (changed || heartbeat) {
        probe.lastEmitValue = value;
        probe.lastEmitMs = now;
        probe.changes += 1;
        if (typeof console !== 'undefined' && typeof console.debug === 'function') {
          const round3 = (v) => (typeof v === 'number' && Number.isFinite(v)
            ? Math.round(v * 1000) / 1000 : v);
          console.debug('[telerobot][grip-probe] hand=' + this.hand
            + ' value=' + round3(value)
            + ' min=' + round3(probe.min) + ' max=' + round3(probe.max)
            + ' pressed=' + (!!this.gripPressed)
            + ' changes=' + probe.changes);
        }
      }
    } catch (_) { /* probe must never break polling */ }
  },

  getGripProbeSnapshot: function() {
    // Read-only probe snapshot for hardware testers (no console scraping).
    try {
      const probe = this._gripProbe || {};
      return {
        hand: this.hand,
        cur: (typeof probe.cur === 'number') ? probe.cur : null,
        min: (typeof probe.min === 'number') ? probe.min : null,
        max: (typeof probe.max === 'number') ? probe.max : null,
        pressed: !!this.gripPressed,
        changes: probe.changes || 0,
      };
    } catch (_) {
      return { hand: this.hand, cur: null, min: null, max: null, pressed: !!this.gripPressed, changes: 0 };
    }
  },

  handleThumbstickReset: function() {
    // Calibration owns controller buttons for the duration of the wizard;
    // never even attempt a reset action from a simultaneous stick hold.
    // The mapping editor suspends teleoperation the same way: a
    // thumbstick-click reset held into the editor must not fire.
    if (window.webSocketManager?.wristPivotCalibrationActive
      || window.webSocketManager?.mappingEditorActive) {
      this.thumbstickResetHoldStart = null;
      return;
    }
    // Only the right controller should trigger reset.
    if (this.hand !== 'right') {
      return;
    }

    const now = performance.now();

    if (!this.thumbstickButtonPressed) {
      this.thumbstickResetHoldStart = null;
      return;
    }

    if (this.thumbstickResetHoldStart === null) {
      this.thumbstickResetHoldStart = now;
      return;
    }

    const heldMs = now - this.thumbstickResetHoldStart;
    const sinceLastResetMs = now - this.lastThumbstickResetTime;

    if (
      heldMs >= this.thumbstickResetHoldMs &&
      sinceLastResetMs >= this.thumbstickResetCooldownMs
    ) {
      if (window.webSocketManager && window.webSocketManager.isConnected) {
        console.log('🔄 Thumbstick hold reset triggered');

        window.webSocketManager.triggerAction('reset', 500).catch((error) => {
          console.error('❌ Thumbstick reset failed:', error);
        });

        this.lastThumbstickResetTime = now;

        // Keep the hold start at now so holding the stick cannot repeatedly
        // trigger reset faster than the cooldown.
        this.thumbstickResetHoldStart = now;
      }
    }
  },

  getRawTrackedPose: function() {
    // The controller entity's tracked pose is the source of truth used by the
    // existing teleop path. Capture it before clutch-relative deltas, axis
    // remapping, smoothing, or EE construction. Do not use getWorldPosition:
    // a parent rig transform would turn this into a different reference frame
    // than the controller pose consumed by B6.0.
    const object3D = this.el.object3D;
    if (!object3D || !object3D.position || !object3D.quaternion) return null;
    // Once the renderer exposes WebXR session state, require the current
    // selected-hand XRInputSource on every sample.  A-Frame retains the last
    // Object3D transform after source removal, so controllerTracked alone is
    // not sufficient to prove that a pose is live.
    if (this.hasXRSessionSource()) {
      const source = this.getControllerInputSource();
      if (!source) {
        this.controllerTracked = false;
        return null;
      }
      const poseAvailable = this.hasCurrentXRTrackingPose(source);
      if (poseAvailable === false) {
        this.controllerTracked = false;
        return null;
      }
      this.controllerTracked = true;
    }
    if (!this.controllerTracked) {
      const tracked = this.el.components?.['tracked-controls'] || this.el.components?.['meta-touch-controls'];
      if (tracked?.controller || tracked?.gamepad) this.controllerTracked = true;
    }
    if (!this.controllerTracked || object3D.visible === false || this.el.getAttribute?.('visible') === false || this.el.getAttribute?.('visible') === 'false') return null;
    return {
      position: object3D.position.clone ? object3D.position.clone() : object3D.position,
      quaternion: object3D.quaternion.clone ? object3D.quaternion.clone() : object3D.quaternion
    };
  },

  getWorldTrackedPose: function(rawTrackedPose) {
    // HOME is rendered as a direct child of the scene, so its visual guide
    // needs the controller's world pose. Keep the raw/local pose above for
    // the B6.0 solver sample contract; this conversion is visual-only.
    const object3D = this.el.object3D;
    if (!rawTrackedPose || !object3D
      || typeof object3D.getWorldPosition !== 'function'
      || typeof object3D.getWorldQuaternion !== 'function'
      || typeof THREE?.Vector3 !== 'function'
      || typeof THREE?.Quaternion !== 'function') return rawTrackedPose;
    const position = new THREE.Vector3();
    const quaternion = new THREE.Quaternion();
    object3D.getWorldPosition(position);
    object3D.getWorldQuaternion(quaternion);
    return { position, quaternion };
  },

  getEffectivePivotConfig: function() {
    // Prefer the manager's single validated helper; the manual fallback
    // applies the same canonical exclusion (Natural Arc On forces pivot
    // effective Off) so focused harnesses with a partial manager stub keep
    // exact baseline semantics. The key carries the effective On/Off plus
    // the arc exclusion state, so an Arc toggle mid-grip relatches to the
    // current pose with an exact zero-delta frame like the offset path.
    const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
    if (manager && typeof manager.getEffectiveWristPivotConfig === 'function') {
      try {
        const config = manager.getEffectiveWristPivotConfig(this.hand);
        const mode = normalizeWristPivotOnOff(config && (config.mode !== undefined ? config.mode : config.requested));
        if (config && Array.isArray(config.offset)) return { mode, offset: config.offset.slice(), key: String(config.key) };
        return { mode, offset: null, key: String((config && config.key) || 'fallback') };
      } catch (_) { /* fall through to the manual read below */ }
    }
    const arcOn = !!(manager && manager.runtimeSettings
      && manager.runtimeSettings.natural_wrist_arc === 'On');
    let mode = normalizeWristPivotOnOff(manager && manager.runtimeSettings
      && manager.runtimeSettings.wrist_pivot_compensation);
    if (arcOn) mode = 'Off';
    let offset = null;
    if (mode !== 'Off') {
      const value = manager && manager.wristPivotCalibrations && manager.wristPivotCalibrations[this.hand]
        && manager.wristPivotCalibrations[this.hand].offset_m;
      if (Array.isArray(value) && value.length === 3) {
        const parsed = value.map(Number);
        if (parsed.every(Number.isFinite)) offset = parsed;
      }
    }
    return { mode, offset, key: `${mode}|arc:${arcOn ? 'On' : 'Off'}|${this.hand}|${offset ? offset.join(',') : 'none'}` };
  },

  getDiagnosticPivotOffset: function() {
    // Validated per-hand offset for the diagnostic ON path, read
    // independently of the configured Off/On mode so the ON hypothesis
    // is computable even when the selected mode is OFF. Strict per-hand:
    // a missing/malformed record for THIS hand yields null, never a
    // substitute from the other hand.
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      if (manager && typeof manager._validWristPivotOffset === 'function') {
        const offset = manager._validWristPivotOffset(
          (manager.wristPivotCalibrations || {})[this.hand]
        );
        return offset ? offset.slice() : null;
      }
      const value = manager && manager.wristPivotCalibrations && manager.wristPivotCalibrations[this.hand]
        && manager.wristPivotCalibrations[this.hand].offset_m;
      if (Array.isArray(value) && value.length === 3) {
        const parsed = value.map(Number);
        if (parsed.every(Number.isFinite)) return parsed;
      }
    } catch (_) { /* no diagnostic offset */ }
    return null;
  },

  resetPivotAbRun: function() {
    // Latch a diagnostic-fixed reference at grip-down and reset the
    // position-only accumulator. Kept independent of the production
    // mid-grip relatch so one grip window yields one comparable run.
    try {
      this.pivotAbRef = {
        position: this.grabStartPosition.clone(),
        quaternion: (this.grabStartQuaternion && typeof this.grabStartQuaternion.clone === 'function')
          ? this.grabStartQuaternion.clone()
          : this.el.object3D.quaternion.clone(),
      };
    } catch (_) {
      this.pivotAbRef = null;
    }
    this.pivotAbRun = {
      frames: 0,
      offSumSq: 0, onSumSq: 0,
      offMax: 0, onMax: 0,
      offPath: 0, onPath: 0,
      offStepMax: 0, onStepMax: 0,
      offPrev: [0, 0, 0], onPrev: [0, 0, 0],
      offLast: [0, 0, 0], onLast: [0, 0, 0],
      onAvailable: true,
    };
  },

  accumulatePivotAbSample: function(position, quaternion) {
    const run = this.pivotAbRun;
    if (!run || !this.pivotAbRef) return;
    let offVec;
    try {
      offVec = computeGrabDelta({
        position, quaternion,
        grabStartPosition: this.pivotAbRef.position,
        grabStartQuaternion: this.pivotAbRef.quaternion,
        grabYawQuaternion: this.grabYawQuaternion,
        pivotOffset: null,
      });
    } catch (_) {
      return;
    }
    let onVec = null;
    const diagOffset = this.getDiagnosticPivotOffset();
    // The ON hypothesis always uses the Full helper math from the same raw
    // pose (OFF-vs-FULL hypothetical); it never alters the production delta.
    if (diagOffset) {
      try {
        onVec = computeGrabDelta({
          position, quaternion,
          grabStartPosition: this.pivotAbRef.position,
          grabStartQuaternion: this.pivotAbRef.quaternion,
          grabYawQuaternion: this.grabYawQuaternion,
          pivotOffset: diagOffset,
        });
      } catch (_) {
        onVec = null;
      }
    }
    if (!onVec) run.onAvailable = false;
    const accumulate = (key, vec, prevKey) => {
      const mm = [vec[0] * 1000, vec[1] * 1000, vec[2] * 1000];
      const norm = Math.sqrt(mm[0] * mm[0] + mm[1] * mm[1] + mm[2] * mm[2]);
      run[key + 'SumSq'] += norm * norm;
      if (norm > run[key + 'Max']) run[key + 'Max'] = norm;
      const prev = run[prevKey];
      const step = Math.sqrt(
        (mm[0] - prev[0]) * (mm[0] - prev[0])
        + (mm[1] - prev[1]) * (mm[1] - prev[1])
        + (mm[2] - prev[2]) * (mm[2] - prev[2])
      );
      run[key + 'Path'] += step;
      if (step > run[key + 'StepMax']) run[key + 'StepMax'] = step;
      run[prevKey] = mm;
      run[key + 'Last'] = mm;
    };
    accumulate('off', offVec, 'offPrev');
    if (onVec) accumulate('on', onVec, 'onPrev');
    run.frames += 1;
  },

  emitPivotAbSummary: function() {
    // Exactly one summary per grip window, on release, only when the run
    // holds enough frames. Guarded by the existing manager socket; never
    // alters the selected runtime mode or the FramePacket stream.
    const run = this.pivotAbRun;
    if (!run || run.frames < 5) return;
    const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
    if (!manager) return;
    let socketOpen = false;
    try {
      const expectedOpen = (typeof WebSocket !== 'undefined' && typeof WebSocket.OPEN !== 'undefined')
        ? WebSocket.OPEN : 1;
      socketOpen = !!(manager.isConnected && manager.socket && manager.socket.readyState === expectedOpen);
    } catch (_) {
      socketOpen = false;
    }
    if (!socketOpen) return;
    const normOf = (v) => Math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]);
    const offRms = Math.sqrt(run.offSumSq / run.frames);
    const onRms = run.onAvailable ? Math.sqrt(run.onSumSq / run.frames) : 0;
    // Emit the canonical configured token ("Off"/"On"; legacy "Full" reads
    // as "On"). When the mode is Off the ON hypothetical above is still the
    // Full correction (OFF-vs-FULL); see accumulatePivotAbSample.
    let mode = 'Off';
    try {
      mode = normalizeWristPivotOnOff(this.getEffectivePivotConfig().mode);
    } catch (_) { /* keep default */ }
    const payload = {
      type: 'wrist_pivot_ab',
      hand: this.hand,
      mode,
      frames: run.frames,
      off_net_mm: normOf(run.offLast),
      on_net_mm: run.onAvailable ? normOf(run.onLast) : 0,
      off_rms_mm: offRms,
      on_rms_mm: onRms,
      off_max_mm: run.offMax,
      on_max_mm: run.onAvailable ? run.onMax : 0,
      off_path_mm: run.offPath,
      on_path_mm: run.onAvailable ? run.onPath : 0,
      off_step_max_mm: run.offStepMax,
      on_step_max_mm: run.onAvailable ? run.onStepMax : 0,
      reduction_pct: (run.onAvailable && offRms > 0) ? ((offRms - onRms) / offRms) * 100 : 0,
      on_available: run.onAvailable,
    };
    try {
      manager.socket.send(JSON.stringify(payload));
    } catch (_) { /* diagnostic must never break teleop */ }
  },

  onGripDown: function() {
    if (!this.el.object3D) return;
    // Physical event: record grip state and re-sample the resolver. The
    // logical rising-edge handler runs ONLY from a resolver edge below.
    // Authoritative event: any poll-disagreement streak is stale.
    this.gripPressed = true;
    this._gripReleaseMismatchCount = 0;
    if (!this._ensureControlResolver()) {
      // Legacy path (bindings.js absent): direct latch, exact pre-B7 body.
      this._onEngageRising();
      return;
    }
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  _onEngageRising: function() {
    if (!this.el.object3D) {
      // The component cannot latch without a pose; force-release the
      // resolver as well so the resolver-side engaged state cannot disagree
      // with the component.
      try {
        if (this.controlResolver && typeof this.controlResolver.forceRelease === 'function') {
          this.controlResolver.forceRelease('missing-object3d');
        }
      } catch (_) { /* release must never break sampling */ }
      return;
    }

    this.isGrabbing = true;
    // Save current position and rotation as the reference point
    this.grabStartPosition.copy(this.el.object3D.position);
    this.grabStartRotation.copy(this.el.object3D.rotation);
    if (this.grabStartQuaternion && typeof this.grabStartQuaternion.copy === 'function') {
      this.grabStartQuaternion.copy(this.el.object3D.quaternion);
    }
    try {
      this.grabPivotConfigKey = this.getEffectivePivotConfig().key;
    } catch (_) {
      this.grabPivotConfigKey = null;
    }
    try {
      this.resetPivotAbRun();
    } catch (_) {
      this.pivotAbRun = null;
      this.pivotAbRef = null;
    }
    
    // Get the controller's backward direction (positive Z in local space)
    // This makes Z axis point where the back of the controller is facing
    const backward = new THREE.Vector3(0, 0, 1);
    backward.applyQuaternion(this.el.object3D.quaternion);
    
    // Calculate the Y-axis rotation (yaw) from the backward direction projected onto XZ plane
    // This gives us the angle the controller's back is pointing around the global Y axis
    this.grabYawAngle = Math.atan2(backward.x, backward.z);
    
    // Create a quaternion for this Y rotation (to rotate axes to match grab direction)
    this.grabYawQuaternion.setFromAxisAngle(new THREE.Vector3(0, 1, 0), this.grabYawAngle);
  },

  onGripUp: function() {
    // Physical event: record grip state and re-sample the resolver. The
    // logical falling-edge handler runs ONLY from a resolver edge below.
    this.gripPressed = false;
    this._gripReleaseMismatchCount = 0;
    if (!this._ensureControlResolver()) {
      // Legacy path (bindings.js absent): direct release, exact pre-B7 body.
      this._onEngageFalling();
      return;
    }
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break input events */ }
  },

  _onEngageFalling: function() {
    this.isGrabbing = false;
    try {
      this.emitPivotAbSummary();
    } catch (_) { /* diagnostic must never break teleop */ }
    this.pivotAbRun = null;
    this.pivotAbRef = null;
  },

  createAxes: function() {
    const data = this.data;
    const offset = data.offset;

    // Container for all axes
    this.axesContainer = document.createElement('a-entity');
    this.axesContainer.setAttribute('position', `${offset.x} ${offset.y} ${offset.z}`);
    this.el.appendChild(this.axesContainer);

    // Create X axis (Red)
    this.xAxis = this.createAxis('red', { x: 1, y: 0, z: 0 }, 'X');
    this.axesContainer.appendChild(this.xAxis.container);

    // Create Y axis (Green)
    this.yAxis = this.createAxis('green', { x: 0, y: 1, z: 0 }, 'Y');
    this.axesContainer.appendChild(this.yAxis.container);

    // Create Z axis (Blue)
    this.zAxis = this.createAxis('blue', { x: 0, y: 0, z: 1 }, 'Z');
    this.axesContainer.appendChild(this.zAxis.container);
  },

  createAxis: function(color, direction, label) {
    const data = this.data;
    const container = document.createElement('a-entity');

    // Calculate rotation to align cylinder with direction
    let rotation = { x: 0, y: 0, z: 0 };
    if (direction.x === 1) {
      rotation.z = -90;
    } else if (direction.z === 1) {
      rotation.x = 90;
    }
    // Y axis stays at default rotation

    // Arrow shaft (cylinder)
    const shaft = document.createElement('a-cylinder');
    shaft.setAttribute('color', color);
    shaft.setAttribute('radius', data.arrowRadius);
    shaft.setAttribute('height', data.arrowLength);
    shaft.setAttribute('rotation', `${rotation.x} ${rotation.y} ${rotation.z}`);
    
    // Position shaft so it starts from origin
    const shaftOffset = data.arrowLength / 2;
    shaft.setAttribute('position', `${direction.x * shaftOffset} ${direction.y * shaftOffset} ${direction.z * shaftOffset}`);
    container.appendChild(shaft);

    // Arrow head (cone)
    const cone = document.createElement('a-cone');
    cone.setAttribute('color', color);
    cone.setAttribute('radius-bottom', data.coneRadius);
    cone.setAttribute('radius-top', 0);
    cone.setAttribute('height', data.coneLength);
    cone.setAttribute('rotation', `${rotation.x} ${rotation.y} ${rotation.z}`);
    
    // Position cone at end of shaft
    const coneOffset = data.arrowLength + data.coneLength / 2;
    cone.setAttribute('position', `${direction.x * coneOffset} ${direction.y * coneOffset} ${direction.z * coneOffset}`);
    container.appendChild(cone);

    // Axis label with value
    const labelText = document.createElement('a-text');
    labelText.setAttribute('value', `${label}: 0.00`);
    labelText.setAttribute('color', color);
    labelText.setAttribute('align', 'center');
    labelText.setAttribute('width', data.textSize * 25);
    labelText.setAttribute('rotation', '-90 0 0');
    
    const labelOffset = data.arrowLength + data.coneLength + 0.015;
    labelText.setAttribute('position', `${direction.x * labelOffset} ${direction.y * labelOffset} ${direction.z * labelOffset}`);
    container.appendChild(labelText);

    return { container, shaft, cone, label: labelText, axisName: label };
  },

  tick: function() {
    if (!this.el.object3D) {
      // Degraded-path safety: without a pose the tick cannot sample, so an
      // engaged latch would persist and the first frame after recovery would
      // send a large delta. Force-release for ALL schemes here (including
      // Standard: this is a degraded path, not normal teleop) and run the
      // falling-edge handler if engaged. Cheap and idempotent: forceRelease
      // on a disengaged resolver only re-arms the fresh-engage latch, and
      // the handler runs only when isGrabbing is set.
      try {
        const resolver = this._ensureControlResolver();
        if (resolver && typeof resolver.forceRelease === 'function') {
          resolver.forceRelease('missing-object3d');
        }
      } catch (_) { /* release must never break the tick */ }
      if (this.isGrabbing) {
        try {
          this._onEngageFalling();
        } catch (_) { /* release must never break the tick */ }
      }
      return;
    }
    const rawTrackedPose = this.getRawTrackedPose();
    let worldTrackedPose = rawTrackedPose ? this.getWorldTrackedPose(rawTrackedPose) : null;
    if (rawTrackedPose && this.hasXRSessionSource()) {
      // Keep the guide/readiness feed on the same current XRFrame -> scene
      // world conversion that the press-time gate uses.
      const liveWorldPose = this.getCurrentLiveWorldPose();
      worldTrackedPose = liveWorldPose ? {
        position: { x: liveWorldPose.position[0], y: liveWorldPose.position[1], z: liveWorldPose.position[2] },
        quaternion: { x: liveWorldPose.rotation[0], y: liveWorldPose.rotation[1], z: liveWorldPose.rotation[2], w: liveWorldPose.rotation[3] }
      } : null;
    }
    if (worldTrackedPose && typeof window.webSocketManager?.updateWristPivotWorldPose === 'function') {
      window.webSocketManager.updateWristPivotWorldPose(this.hand,
        [worldTrackedPose.position.x, worldTrackedPose.position.y, worldTrackedPose.position.z],
        [worldTrackedPose.quaternion.x, worldTrackedPose.quaternion.y, worldTrackedPose.quaternion.z, worldTrackedPose.quaternion.w]);
    } else if (worldTrackedPose && typeof window.webSocketManager?.updateWristPivotHomePose === 'function') {
      // Compatibility with focused B6.1 harnesses and older page bundles.
      window.webSocketManager.updateWristPivotHomePose(this.hand,
        [worldTrackedPose.position.x, worldTrackedPose.position.y, worldTrackedPose.position.z],
        [worldTrackedPose.quaternion.x, worldTrackedPose.quaternion.y, worldTrackedPose.quaternion.z, worldTrackedPose.quaternion.w]);
    } else if (typeof window.webSocketManager?.clearWristPivotCurrentWorldPose === 'function') {
      // A retained Object3D pose is not a current tracking reading; make the
      // pre-gesture HOME sanity check show RETURN TO HOME instead of reusing it.
      window.webSocketManager.clearWristPivotCurrentWorldPose(this.hand);
    }
    if (rawTrackedPose && typeof window.webSocketManager?.collectWristPivotPose === 'function') {
      window.webSocketManager.collectWristPivotPose(this.hand,
        [rawTrackedPose.position.x, rawTrackedPose.position.y, rawTrackedPose.position.z],
        [rawTrackedPose.quaternion.x, rawTrackedPose.quaternion.y, rawTrackedPose.quaternion.z, rawTrackedPose.quaternion.w]);
    }

    const position = this.el.object3D.position;
    const rotation = this.el.object3D.rotation;

    // Counter-rotate the axes container to keep arrows aligned with reference frame
    if (this.axesContainer && this.axesContainer.object3D) {
      // Get the parent's (controller's) world quaternion
      const parentWorldQuaternion = new THREE.Quaternion();
      this.el.object3D.getWorldQuaternion(parentWorldQuaternion);
      
      // Invert it to cancel out all rotations from the parent chain
      parentWorldQuaternion.invert();
      
      if (this.isGrabbing) {
        // When grabbing, rotate axes to align with grab direction
        // First cancel parent rotation, then apply grab yaw rotation
        this.axesContainer.object3D.quaternion.copy(parentWorldQuaternion);
        this.axesContainer.object3D.quaternion.multiply(this.grabYawQuaternion);
      } else {
        // When not grabbing, keep axes aligned with global axes (no rotation in world space)
        this.axesContainer.object3D.quaternion.copy(parentWorldQuaternion);
      }
    }

    // Calculate display values - either delta (when grabbing) or absolute
    let displayX, displayY, displayZ;
    let prefix = '';
    
    if (this.isGrabbing) {
      prefix = 'Δ';
      if (this.data.showPosition) {
        // Browser-side wrist-pivot correction on absolute poses:
        // currentPivot = p + R*r, referencePivot = p0 + R0*r, then the
        // existing grab-yaw transform. OFF (or invalid offset) is the exact
        // original delta path with no pivot math at all.
        let pivotOffset = null;
        let pivotKey = null;
        try {
          const config = this.getEffectivePivotConfig();
          pivotOffset = config.offset;
          pivotKey = config.key;
        } catch (_) {
          pivotOffset = null;
          pivotKey = null;
        }
        if (pivotKey !== null && pivotKey !== this.grabPivotConfigKey) {
          // B5.1-style rearm: an effective-config/offset change while
          // grabbing resets the reference to the CURRENT absolute pose, so
          // the toggle itself generates no motion. grabYawQuaternion is
          // intentionally kept.
          this.grabStartPosition.copy(position);
          if (this.grabStartQuaternion && typeof this.grabStartQuaternion.copy === 'function') {
            this.grabStartQuaternion.copy(this.el.object3D.quaternion);
          }
          this.grabPivotConfigKey = pivotKey;
          pivotOffset = null;
          const zeroDelta = new THREE.Vector3(0, 0, 0);
          displayX = zeroDelta.x;
          displayY = zeroDelta.y;
          displayZ = zeroDelta.z;
        } else {
          // The pure helper keys only on pivotOffset: null is the exact
          // original delta (Off), a validated offset is the Full correction.
          const delta = computeGrabDelta({
            position,
            quaternion: this.el.object3D.quaternion,
            grabStartPosition: this.grabStartPosition,
            grabStartQuaternion: this.grabStartQuaternion,
            grabYawQuaternion: this.grabYawQuaternion,
            pivotOffset,
          });
          displayX = delta[0];
          displayY = delta[1];
          displayZ = delta[2];
          // B6.2 diagnostic: accumulate BOTH hypothetical paths from this
          // same raw pose. Uses its own grip-down reference; never alters
          // the production delta above.
          try {
            this.accumulatePivotAbSample(position, this.el.object3D.quaternion);
          } catch (_) { /* diagnostic must never break teleop */ }
        }
      }
      if (this.data.showRotation) {
        // For rotation, show delta relative to grab start rotation
        displayX = THREE.MathUtils.radToDeg(rotation.x - this.grabStartRotation.x);
        displayY = THREE.MathUtils.radToDeg(rotation.y - this.grabStartRotation.y);
        displayZ = THREE.MathUtils.radToDeg(rotation.z - this.grabStartRotation.z);
      }
    } else {
      if (this.data.showPosition) {
        displayX = position.x;
        displayY = position.y;
        displayZ = position.z;
      }
      if (this.data.showRotation) {
        displayX = THREE.MathUtils.radToDeg(rotation.x);
        displayY = THREE.MathUtils.radToDeg(rotation.y);
        displayZ = THREE.MathUtils.radToDeg(rotation.z);
      }
    }

    if (this.data.showPosition) {
      this.xAxis.label.setAttribute('value', `${prefix}X: ${displayX.toFixed(2)}`);
      this.yAxis.label.setAttribute('value', `${prefix}Y: ${displayY.toFixed(2)}`);
      this.zAxis.label.setAttribute('value', `${prefix}Z: ${displayZ.toFixed(2)}`);
    }

    if (this.data.showRotation) {
      this.xAxis.label.setAttribute('value', `${prefix}X: ${displayX.toFixed(0)}°`);
      this.yAxis.label.setAttribute('value', `${prefix}Y: ${displayY.toFixed(0)}°`);
      this.zAxis.label.setAttribute('value', `${prefix}Z: ${displayZ.toFixed(0)}°`);
    }
    
    // Refresh trigger/A/B/thumbstick-click state from WebXR gamepad before sending.
    // B7 tick-sample engage race: the display/pos values above were computed
    // from the PRE-sample engage state, but pollGamepadInputs() +
    // _sampleControlBindings() below can flip isGrabbing inside this same tick
    // (a polled trigger crossing the clutch threshold latches the reference
    // at the current pose via _onEngageRising). Transmitting the pre-sample
    // display values with the post-sample enabled=true would leak the
    // absolute pose (branched on stale isGrabbing=false) as a phantom step
    // that winds up the real IK. Whenever sampling flips the engage state,
    // the correct frame is exactly zero: a rising edge just latched at the
    // current pose (delta zero by construction), and a falling edge transmits
    // disabled. Frames with no edge are byte-identical to before.
    const preSampleGrabbing = this.isGrabbing;
    this.pollGamepadInputs();
    // Continuity: calibration deactivation is a control-session boundary for
    // every effective scheme (including Standard). The manager's
    // setWristPivotCalibrationActive(false) already emits its own neutral
    // handshake; this only releases the logical engage latch so the next
    // live frame cannot resume engaged with a pre-suspension reference.
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      const calActive = !!(manager && manager.wristPivotCalibrationActive);
      if (this._lastCalibrationActive === undefined) {
        this._lastCalibrationActive = calActive;
      } else if (this._lastCalibrationActive && !calActive) {
        this._forceControlRelease('calibration-deactivated');
      }
      this._lastCalibrationActive = calActive;
    } catch (_) { /* continuity release is best-effort */ }
    // Feed the resolver with the freshly polled trigger/A/B values. The
    // resolved outputs below drive the packet; `pos` keeps using
    // this.isGrabbing (the logical resolver value). The wire protocol and
    // the updateControllerData call shape are unchanged.
    try {
      this._sampleControlBindings();
    } catch (_) { /* sampling must never break the tick */ }
    if (this.isGrabbing !== preSampleGrabbing) {
      // Engage edge fired inside this tick's own sample (see above): discard
      // the stale pre-sample display values and the stale label prefix. The
      // fresh latch sits exactly at the current pose (rising) or the frame is
      // disabled (falling), so the consistent packet is exactly zero.
      displayX = 0;
      displayY = 0;
      displayZ = 0;
      prefix = this.isGrabbing ? 'Δ' : '';
      if (this.data.showPosition) {
        this.xAxis.label.setAttribute('value', `${prefix}X: ${displayX.toFixed(2)}`);
        this.yAxis.label.setAttribute('value', `${prefix}Y: ${displayY.toFixed(2)}`);
        this.zAxis.label.setAttribute('value', `${prefix}Z: ${displayZ.toFixed(2)}`);
      }
      if (this.data.showRotation) {
        this.xAxis.label.setAttribute('value', `${prefix}X: ${displayX.toFixed(0)}°`);
        this.yAxis.label.setAttribute('value', `${prefix}Y: ${displayY.toFixed(0)}°`);
        this.zAxis.label.setAttribute('value', `${prefix}Z: ${displayZ.toFixed(0)}°`);
      }
    }
    const resolvedTrigger = (typeof this._resolvedTrigger === 'number')
      ? this._resolvedTrigger : this.triggerValue;
    const resolvedJoystickX = (typeof this._resolvedJoystickX === 'number')
      ? this._resolvedJoystickX : this.joystickX;
    this.handleThumbstickReset();

    // Send controller delta data via WebSocket if connected
    if (window.webSocketManager && window.webSocketManager.isConnected) {
      // Position as [x, y, z] array (delta when grabbing, zero otherwise)
      const pos = this.isGrabbing ?
        [displayX || 0, displayY || 0, displayZ || 0] :
        [0, 0, 0];

      // Rotation as quaternion [x, y, z, w] array
      // Get current quaternion from controller
      const quaternion = this.el.object3D.quaternion;
      const rot = [quaternion.x, quaternion.y, quaternion.z, quaternion.w];

      // enabled = isGrabbing (logical resolver value)
      const enabled = this.isGrabbing;

      // Update controller data in WebSocket manager (PosePacket format)
      window.webSocketManager.updateControllerData(
        this.hand,
        pos,
        rot,
        resolvedJoystickX,
        enabled,
        {
          trigger: resolvedTrigger,
          buttonA: this.buttonA,
          buttonB: this.buttonB
        }
      );
      
      // Send data (the manager will batch both controllers' data as FramePacket)
      window.webSocketManager.sendControllerData();
    }
  },

  remove: function() {
    try {
      if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
        if (this._onRuntimeSettingsEvent) {
          window.removeEventListener('telerobot-runtime-settings', this._onRuntimeSettingsEvent);
        }
        if (this._onRuntimeSettingsAckEvent) {
          window.removeEventListener('telerobot-runtime-settings-ack', this._onRuntimeSettingsAckEvent);
        }
      }
    } catch (_) { /* listener removal is best-effort */ }
    try {
      const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
      if (manager && typeof manager.removeConnectionChangeListener === 'function'
        && this._onControlConnectionStatus) {
        manager.removeConnectionChangeListener(this._onControlConnectionStatus);
      }
    } catch (_) { /* listener removal is best-effort */ }
    this._onRuntimeSettingsEvent = null;
    this._onRuntimeSettingsAckEvent = null;
    this._onControlConnectionStatus = null;
    // Probe teardown (diagnostic only): drop this hand's snapshot entry so a
    // removed controller never serves a stale reading. Best-effort; probe
    // behavior is otherwise unchanged.
    try {
      if (typeof window !== 'undefined' && window && window.__telerobotGripProbe) {
        delete window.__telerobotGripProbe[this.hand];
      }
    } catch (_) { /* probe teardown must never break remove() */ }
    if (typeof window.webSocketManager?.setWristPivotPrimaryButtonState === 'function') {
      window.webSocketManager.setWristPivotPrimaryButtonState(this.hand, false);
    }
    if (typeof window.webSocketManager?.abortWristPivotCapture === 'function') {
      window.webSocketManager.abortWristPivotCapture(this.hand, 'controller removed');
    }
    window.telerobotHaptics?.unregisterController(this.hand, this);
    // Remove event listeners
    this.el.removeEventListener('gripdown', this.onGripDown);
    this.el.removeEventListener('gripup', this.onGripUp);
    this.el.removeEventListener('squeezestart', this.onGripDown);
    this.el.removeEventListener('squeezeend', this.onGripUp);
    this.el.removeEventListener('thumbstickmoved', this.onThumbstickMoved);
    this.el.removeEventListener('axismove', this.onThumbstickMoved);
    this.el.removeEventListener('triggerchanged', this.onTriggerChanged);
    this.el.removeEventListener('abuttondown', this.onAButtonDown);
    this.el.removeEventListener('abuttonup', this.onAButtonUp);
    this.el.removeEventListener('xbuttondown', this.onAButtonDown);
    this.el.removeEventListener('xbuttonup', this.onAButtonUp);
    this.el.removeEventListener('bbuttondown', this.onBButtonDown);
    this.el.removeEventListener('bbuttonup', this.onBButtonUp);
    this.el.removeEventListener('controllerconnected', this.onControllerConnected);
    this.el.removeEventListener('controllerdisconnected', this.onControllerDisconnected);
    
    if (this.axesContainer && this.axesContainer.parentNode) {
      this.axesContainer.parentNode.removeChild(this.axesContainer);
    }
  }
});
