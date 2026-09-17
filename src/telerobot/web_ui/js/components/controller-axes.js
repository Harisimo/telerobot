/**
 * Controller Axes Component
 * Displays 3D axis arrows (X, Y, Z) on top of controllers with value labels
 * When grab button is held, shows delta values from the grab start position
 */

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

    // Additional controller inputs forwarded to Python.
    // Grip/enabled remains the sculpting control.
    // Trigger will later control the gripper.
    // A/B will later control base rotation.
    this.triggerValue = 0;
    this.buttonA = false;
    this.buttonB = false;
    this.primaryButtonWasPressed = false;
    this.buttonsRaw = [];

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
    
    this.createAxes();
    this.tick = AFRAME.utils.throttleTick(this.tick, 16, this); // ~60fps for smooth rotation
  },

  onThumbstickMoved: function(evt) {
    // Thumbstick left/right.
    if (evt.detail && typeof evt.detail.x === 'number') {
      this.joystickX = evt.detail.x;
    } else if (evt.detail && evt.detail.axis && evt.detail.axis.length >= 2) {
      // axismove event format: axis[0] = x, axis[1] = y
      this.joystickX = evt.detail.axis[0];
    }
  },

  onTriggerChanged: function(evt) {
    if (evt.detail && typeof evt.detail.value === 'number') {
      this.triggerValue = evt.detail.value;
    }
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
  },

  onAButtonUp: function() {
    this.buttonA = false;
    this.primaryButtonWasPressed = false;
    if (typeof window.webSocketManager?.setWristPivotPrimaryButtonState === 'function') {
      window.webSocketManager.setWristPivotPrimaryButtonState(this.hand, false);
    }
  },

  onBButtonDown: function() {
    this.buttonB = true;
  },

  onBButtonUp: function() {
    this.buttonB = false;
  },

  onControllerConnected: function() {
    this.controllerTracked = true;
  },

  onControllerDisconnected: function() {
    this.controllerTracked = false;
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
  },

  handleThumbstickReset: function() {
    // Calibration owns controller buttons for the duration of the wizard;
    // never even attempt a reset action from a simultaneous stick hold.
    if (window.webSocketManager?.wristPivotCalibrationActive) {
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
    if (!this.el.object3D) return;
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
    this.pollGamepadInputs();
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
      
      // enabled = isGrabbing
      const enabled = this.isGrabbing;
      
      // Update controller data in WebSocket manager (PosePacket format)
      window.webSocketManager.updateControllerData(
        this.hand,
        pos,
        rot,
        this.joystickX,
        enabled,
        {
          trigger: this.triggerValue,
          buttonA: this.buttonA,
          buttonB: this.buttonB
        }
      );
      
      // Send data (the manager will batch both controllers' data as FramePacket)
      window.webSocketManager.sendControllerData();
    }
  },

  remove: function() {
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
