/**
 * WebSocket Manager
 * Handles connection to the VR headset server and sends controller data
 */
class WebSocketManager {
  // Connection status constants
  static STATUS_DISCONNECTED = 'disconnected';
  static STATUS_CONNECTING = 'connecting';
  static STATUS_CONNECTED = 'connected';
  // HOME readiness is evaluated in scene/world metres.  The captured HOME
  // pose, the world-locked guide, and the current press-time XR pose all use
  // this same basis; this is deliberately independent of the B6.0 solver
  // coordinate convention.
  static WRIST_PIVOT_HOME_POSITION_TOLERANCE_M = 0.05;
  // A HOME check must use a current tracked pose, not the last Object3D value
  // retained by A-Frame after a controller loses tracking.  The controller
  // component normally refreshes this every frame (~16 ms); this bound only
  // closes the silent/stalled-frame case before READY can be accepted.
  static WRIST_PIVOT_HOME_POSE_MAX_AGE_MS = 250;

  constructor() {
    this.socket = null;
    this.connectionStatus = WebSocketManager.STATUS_DISCONNECTED;
    // Build WebSocket URL from current origin with port 8080
    // Use wss:// for HTTPS pages, ws:// for HTTP pages
    const origin = new URL(window.location.origin);
    const wsProtocol = origin.protocol === 'https:' ? 'wss:' : 'ws:';
    this.serverUrl = `${wsProtocol}//${origin.hostname}:8080`;
    this.currentAction = 'none'; // Current action pulse sent with controller frames
    this.actionLocked = false; // Prevents multiple actions within 500ms
    // B5 TEMPORARY TEST TOOL (remove after B5 physical validation) — STUTTER-TEST-TOOL
    this._stutterActive = false; // Toggle state: true from ON until stop/failure
    this._stutterStopping = false; // Mid-cycle stop requested; finishes reconnect, then stops
    this._stutterPhase = 'idle'; // 'idle'|'countdown'|'dropping'|'reconnecting'|'between'
    this._stutterTimers = []; // Every timer owned by the tool; all cancelled on stop
    this._stutterCountdownLeft = 0; // Seconds remaining in the 5 s pre-cycle countdown
    this._stutterReconnectPolls = 0; // Reconnect-wait polls elapsed for the current cycle
    this._stutterCountdownTotalS = 5; // Countdown before the first drop (user starts teleop)
    this._stutterDropWaitMs = 1000; // Socket stays closed ~1.0 s (> 0.3 s server staleness)
    this._stutterReconnectCapMs = 3000; // Reconnect-wait cap before permanent fail-stop
    this._stutterReconnectPollMs = 250; // Poll interval while waiting for reconnect
    this._stutterBetweenCyclesMs = 2000; // Idle gap between completed cycle and next drop
    // STUTTER-TEST-TOOL:end
    this._pendingActionTimer = null; // Timer id for the active action pulse
    this._pendingActionResolve = null; // Settle function for the active pulse promise
    this._connectionObservers = []; // Observers for connection state changes
    this._datasetStateObservers = [];
    this.datasetState = { configured: false, recording: false, finalized: false, auto_return: true };
    this._datasetStateTimer = null;
    this._wristPivotCapture = null;
    this._wristPivotCaptureTimer = null;
    this._wristPivotPrimaryButtonState = new Map();
    this.wristPivotCalibrationActive = false;
    // Custom Controller Mapping sub-page suspension (see
    // setMappingEditorActive): while the editor is open, robot teleoperation
    // is suspended for every scheme (updateControllerData neutralizes, the
    // controller-axes sample gate force-releases). Owned here, set by the
    // panel entry/exit hooks, read by controller-axes — the same pattern as
    // wristPivotCalibrationActive. Keyed on the editor being open, NOT on
    // the draft, so a connection change with the editor open keeps the
    // suspension.
    this.mappingEditorActive = false;
    this.wristPivotCalibrations = {};
    // Authoritative applied runtime settings as pushed by the server
    // (on_observation_received on connect + publish_runtime_settings_state on
    // change; payload shape: {type, revision, workspace_scale, ...,
    // wrist_pivot_compensation}). Stored here so the live teleop path can
    // read the applied pivot mode without duplicating calibration storage.
    this.runtimeSettings = {};
    
    // Store controller data
    this.controllerData = {
      left: null,
      right: null
    };
    // Monotonic per-WebSocket FramePacket sequence.  The backend rejects
    // duplicate/out-of-order packets before they can affect ownership/input.
    this.controllerSequence = 0;
    // Set while an intentional Disconnect is being sent. This stops motion
    // while the explicit lifecycle message reaches the backend.
    this.controllerInputSuppressed = false;
    // Buttons use the same trigger as gripper control. Keep a set rather
    // than a boolean so overlapping/cancelled button interactions cannot
    // accidentally re-enable the trigger while another button is pressed.
    this._uiButtonInteractions = new Set();
    // Panel grabs use `grabbable startButtons:triggerdown`, which never
    // registers with the vr-button set above. Track them in a SEPARATE set
    // so a trigger-engage mapping is suppressed during a panel drag (a held
    // trigger would otherwise engage the arm mid-drag), while the
    // trigger-pinning in updateControllerData stays tied ONLY to the
    // vr-button set (panel drags must not change gripper neutralization).
    this._uiGrabInteractions = new Set();
    // AR is mandatory for teleop. If the runtime falls back to a non-AR
    // session, neutralize and close the controller channel immediately.
    window.addEventListener('telerobot-ar-unsupported', () => {
      this.handleUnsupportedAr();
    });
    // An already-active immersive session ending (including headset/session
    // loss outside the page) is a control-session boundary.  Reuse the same
    // neutral/rearm handshake as an unsupported AR request.
    window.addEventListener('telerobot-ar-session-lost', () => {
      this.handleArSessionLoss();
    });
  }

  /** @returns {boolean} Whether the connection is currently established */
  get isConnected() {
    return this.connectionStatus === WebSocketManager.STATUS_CONNECTED;
  }

  /**
   * Subscribe to connection status changes.
   * @param {function(string)} callback - Called with status string when connection state changes
   */
  addConnectionChangeListener(callback) {
    this._connectionObservers.push(callback);
  }

  /**
   * Unsubscribe from connection status changes.
   * @param {function(string)} callback - The callback to remove
   */
  removeConnectionChangeListener(callback) {
    this._connectionObservers = this._connectionObservers.filter(cb => cb !== callback);
  }

  addDatasetStateListener(callback) {
    this._datasetStateObservers.push(callback);
  }

  removeDatasetStateListener(callback) {
    this._datasetStateObservers = this._datasetStateObservers.filter(cb => cb !== callback);
  }

  _notifyDatasetState(state) {
    this.datasetState = {
      configured: state.configured === true,
      recording: state.recording === true,
      finalized: state.finalized === true,
      auto_return: state.auto_return !== false
    };
    for (const cb of this._datasetStateObservers) {
      try { cb(this.datasetState); } catch (e) { console.error('Dataset state observer error:', e); }
    }
  }

  requestDatasetState() {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      return false;
    }
    this.socket.send(JSON.stringify({ type: 'get_dataset_state' }));
    return true;
  }

  _startDatasetStatePolling() {
    this._stopDatasetStatePolling();
    this.requestDatasetState();
    this._datasetStateTimer = setInterval(() => this.requestDatasetState(), 1000);
  }

  _stopDatasetStatePolling() {
    if (this._datasetStateTimer) {
      clearInterval(this._datasetStateTimer);
      this._datasetStateTimer = null;
    }
  }

  /**
   * Update connection status and notify all observers.
   * @param {string} status - One of: 'disconnected', 'connecting', 'connected'
   */
  _setConnectionStatus(status) {
    this.connectionStatus = status;
    for (const cb of this._connectionObservers) {
      try { cb(status); } catch (e) { console.error('Observer error:', e); }
    }
  }

  /**
   * Connect to the WebSocket server
   * @returns {Promise<boolean>} - True if connected successfully
   */
  connect() {
    return new Promise((resolve, reject) => {
      if (this.isConnected && this.socket) {
        console.log('🔌 WebSocket already connected');
        // Re-emit so a stale panel that missed the transition resyncs
        // when the user presses Connect again.
        this._setConnectionStatus(this.connectionStatus);
        resolve(true);
        return;
      }

      console.log(`🔌 Connecting to WebSocket server at ${this.serverUrl}...`);
      this.clearUiButtonInteractions();
      this.clearPendingAction();
      this.abortWristPivotCapture(null, 'WebSocket replaced');
      this.setWristPivotCalibrationActive(false);
      this.controllerInputSuppressed = false;
      this.controllerSequence = 0;
      this._setConnectionStatus(WebSocketManager.STATUS_CONNECTING);
      
      try {
        const socket = new WebSocket(this.serverUrl);
        this.socket = socket;

        socket.onopen = () => {
          // A reconnect may have replaced this socket while it was opening.
          // Stale callbacks must never change the replacement connection's
          // state or clear its reference.
          if (this.socket !== socket) {
            socket.close();
            reject(new Error('WebSocket connection was superseded'));
            return;
          }
          console.log('✅ WebSocket connected successfully');
          this._setConnectionStatus(WebSocketManager.STATUS_CONNECTED);
          // Claim/re-arm the teleop path with a complete neutral packet before
          // controller ticks can publish physical trigger values.  Quest
          // releases its trigger at 0, while the mapper's hold-neutral value
          // is 0.5, so reconnect must never require a half-press from a user.
          this.sendNeutralControllerHandshake();
          this._startDatasetStatePolling();
          resolve(true);
        };

        socket.onclose = (event) => {
          if (this.socket !== socket) return;
          console.log(`🔌 WebSocket disconnected (code: ${event.code})`);
          this.abortWristPivotCapture(null, 'WebSocket closed');
          this.setWristPivotCalibrationActive(false);
          this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
          // B5 audit hardening: drop a live pulse on unexpected close.
          this.clearPendingAction();
          this._stopDatasetStatePolling();
          this.socket = null;
        };

        socket.onerror = (error) => {
          if (this.socket !== socket) return;
          console.error('❌ WebSocket error:', error);
          this.abortWristPivotCapture(null, 'WebSocket error');
          this.setWristPivotCalibrationActive(false);
          this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
          // B5 audit hardening: drop a live pulse on socket error.
          this.clearPendingAction();
          reject(error);
        };

        socket.onmessage = (event) => {
          if (this.socket !== socket) return;
          try {
            const message = JSON.parse(event.data);
            if (message && message.type === 'controller_state') {
              // Authoritative backend ownership signal: the single source of
              // truth for the Connect button/status. Reuses the existing
              // funnel + observers; no new state store. owner === true
              // connects even if the transport onopen was missed; owner ===
              // false disconnects while the socket stays open.
              if (message.owner === true) {
                this._setConnectionStatus(WebSocketManager.STATUS_CONNECTED);
              } else if (message.owner === false) {
                this.abortWristPivotCapture(null, 'WebSocket observation ownership lost');
                this.setWristPivotCalibrationActive(false);
                this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
                // B5 audit hardening: drop a live pulse when ownership is lost on the open socket.
                this.clearPendingAction();
              }
              return;
            }
            if (message && message.type === 'dataset_state') {
              this._notifyDatasetState(message);
              return;
            }
            if (message && message.type === 'haptic_event') {
              window.telerobotHaptics?.handleEvent(message);
              return;
            }
            if (message && message.type === 'runtime_settings_state') {
              this.runtimeSettings = { ...(message || {}) };
              window.dispatchEvent(new CustomEvent('telerobot-runtime-settings', { detail: message }));
              return;
            }
            if (message && message.type === 'runtime_settings_ack') {
              // ACKs also carry the authoritative applied all-field state;
              // keep the stored copy current so the live path never reads a
              // stale On/Off after an owner handoff or rejected request.
              this.runtimeSettings = { ...this.runtimeSettings, ...(message || {}) };
              window.dispatchEvent(new CustomEvent('telerobot-runtime-settings-ack', { detail: message }));
              return;
            }
            if (message && message.type === 'wrist_pivot_calibration_result') { window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-result', { detail: message })); return; }
            if (message && message.type === 'wrist_pivot_calibration_suspension' && message.accepted === false) {
              const aborted = this.abortWristPivotCapture(null, message.reason || 'calibration suspension rejected');
              if (!aborted) {
                window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-failed', {
                  detail: { hand: null, reason: message.reason || 'calibration suspension rejected' }
                }));
              }
              this.setWristPivotCalibrationActive(false);
              return;
            }
            if (message && message.type === 'wrist_pivot_calibration_state') { this.wristPivotCalibrations = message.calibrations || {}; window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-state', { detail: message })); return; }
            if (message && message.type === 'wrist_pivot_calibration_saved') { if (message.valid) this.wristPivotCalibrations[message.hand] = message.calibration; window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-saved', { detail: message })); return; }
            if (message && message.type === 'wrist_pivot_calibration_cleared') { if (message.valid) delete this.wristPivotCalibrations[message.hand]; window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-cleared', { detail: message })); return; }
            if (message && message.type === 'controller_rearm_required') {
              // Policy takeover/release can force a re-arm while this socket
              // remains open. Preserve the current sequence namespace; only a
              // brand-new connection starts at zero.
              this.abortWristPivotCapture(null, 'WebSocket controller rearm required');
              this.setWristPivotCalibrationActive(false);
              this.clearPendingAction();
              this.sendNeutralControllerHandshake({ resetSequence: false });
              return;
            }
          } catch (error) {
            // Non-JSON messages remain visible for diagnostics.
          }
          console.log('📥 Received message:', event.data);
        };

      } catch (error) {
        console.error('❌ Failed to create WebSocket:', error);
        reject(error);
      }
    });
  }

  /**
   * Disconnect from the WebSocket server
   */
  disconnect() {
    const socket = this.socket;
    this.abortWristPivotCapture(null, 'WebSocket disconnected');
    this.setWristPivotCalibrationActive(false);
    if (socket) {
      console.log('🔌 Disconnecting WebSocket...');
      this.prepareIntentionalDisconnect();
      // Tell the backend why the lifecycle is ending before closing the
      // transport.  This is distinct from a timeout or abnormal close.
      if (socket.readyState === WebSocket.OPEN) {
        try {
          socket.send(JSON.stringify({ type: 'disconnect' }));
        } catch (error) {
          console.warn('⚠️ Could not send intentional disconnect:', error);
        }
      }
      socket.close();
      this.socket = null;
      this.clearUiButtonInteractions();
      this._stopDatasetStatePolling();
      this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
    }
  }

  /**
   * Stop controller motion while sending an intentional Disconnect.
   * The button's trigger is neutral, so it does not move the gripper.
   */
  prepareIntentionalDisconnect() {
    this.controllerInputSuppressed = true;
    this.clearPendingAction();
    this.neutralizeControllerData();
  }

  handleUnsupportedAr() {
    this.handleArSessionLoss();
  }

  handleArSessionLoss() {
    this.clearPendingAction();
    this.prepareIntentionalDisconnect();
    if (!this.isConnected) return;
    // Reuse the established neutral/rearm frame before the intentional
    // disconnect marker so the backend never sees a stale enabled pose.
    this.sendNeutralControllerHandshake({ resetSequence: false });
    this.disconnect();
  }

  /**
   * Temporarily neutralize only gripper input while a VR UI button is held.
   * Pose, grip, joystick, and A/B inputs continue to be published normally.
   */
  beginUiButtonInteraction(button) {
    if (button) this._uiButtonInteractions.add(button);
  }

  /** End one UI button interaction; safe to call during cancellation/removal. */
  endUiButtonInteraction(button) {
    if (button) this._uiButtonInteractions.delete(button);
  }

  /**
   * Begin a UI panel-grab interaction (grabbable triggerdown drag). Kept
   * separate from the vr-button set: grabs suppress trigger-engage but must
   * not trigger the gripper neutralization in updateControllerData.
   */
  beginUiGrabInteraction(el) {
    if (el) this._uiGrabInteractions.add(el);
  }

  /** End one UI panel-grab interaction; safe to call during cancellation/removal. */
  endUiGrabInteraction(el) {
    if (el) this._uiGrabInteractions.delete(el);
  }

  clearUiButtonInteractions() {
    this._uiButtonInteractions.clear();
    this._uiGrabInteractions.clear();
  }

  /**
   * Whether a Quest UI interaction is currently active. The
   * trigger-as-clutch path in controller-axes.js reads this so a trigger
   * press that clicks a UI button or drags a panel can never engage the arm.
   * @returns {boolean} True while either the UI-button or the UI-grab set is non-empty
   */
  hasActiveUiButtonInteraction() {
    return this._uiButtonInteractions.size > 0 || this._uiGrabInteractions.size > 0;
  }

  /**
   * Poll-based lease for stranded UI interactions: clears both the vr-button
   * and the panel-grab sets, but ONLY when the physical trigger is released.
   * The release path is event-only (triggerchanged / intersected-cleared),
   * so a dropped event can strand an entry and suppress a non-Standard
   * clutch indefinitely; the controller-axes poll loop calls this every tick
   * with the live trigger state so stranded entries self-heal. Never cuts a
   * real held drag: a held trigger always returns false with the sets intact.
   * Trigger pinning in updateControllerData is unchanged (vr-button set only).
   * @param {*} triggerDown - truthy while any controller trigger is held
   * @returns {boolean} True when stranded entries were cleared
   */
  reconcileUiInteractions(triggerDown) {
    if (triggerDown) return false;
    if (this._uiButtonInteractions.size === 0 && this._uiGrabInteractions.size === 0) return false;
    this._uiButtonInteractions.clear();
    this._uiGrabInteractions.clear();
    return true;
  }

  neutralizeControllerData() {
    const neutral = () => ({
      pos: [0, 0, 0],
      rot: [0, 0, 0, 1],
      joystickX: 0,
      enabled: false,
      // 0.5 is the neutral gripper command: hold its current position.
      trigger: 0.5,
      buttonA: false,
      buttonB: false
    });
    this.controllerData.left = neutral();
    this.controllerData.right = neutral();
  }

  /** Send sequence zero as the explicit post-connect neutral/rearm packet. */
  sendNeutralControllerHandshake({ resetSequence = true } = {}) {
    if (resetSequence) this.controllerSequence = 0;
    this.neutralizeControllerData();
    return this.sendControllerData({ allowCalibrationNeutral: true });
  }

  /**
   * Toggle connection state
   * @returns {Promise<boolean>} - New connection state
   */
  async toggleConnection() {
    // Prevent toggle while connecting
    if (this.connectionStatus === WebSocketManager.STATUS_CONNECTING) {
      console.log('⏳ Connection in progress, ignoring...');
      return this.isConnected;
    }
    
    if (this.isConnected) {
      this.disconnect();
      return false;
    } else {
      try {
        await this.connect();
        return true;
      } catch (error) {
        return false;
      }
    }
  }

  /**
   * Update controller pose data (matches PosePacket structure)
   * @param {string} hand - 'left' or 'right'
   * @param {number[]} pos - [x, y, z] position array
   * @param {number[]} rot - [x, y, z, w] quaternion rotation array
   * @param {number} joystickX - X-axis joystick value
   * @param {boolean} enabled - Whether the controller is enabled/grabbing
   */
  updateControllerData(hand, pos, rot, joystickX = 0, enabled = false, extra = {}) {
    // Mapping-editor suspension neutralizes exactly like the calibration /
    // disconnect path (enabled=false, gripper hold-neutral, zero roll), but
    // frames still flow so the robot holds the neutral pose while the
    // operator edits. UI raycast/buttons are unaffected (separate path).
    if (this.controllerInputSuppressed || this.wristPivotCalibrationActive
      || this.mappingEditorActive) {
      this.controllerData[hand] = {
        pos: [0, 0, 0],
        rot: [0, 0, 0, 1],
        joystickX: 0,
        enabled: false,
        // Keep the gripper at its current position while disconnecting.
        trigger: 0.5,
        buttonA: false,
        buttonB: false
      };
      return;
    }
    const controllerData = {
      pos: pos,
      rot: rot,
      joystickX: joystickX,
      enabled: enabled,
      ...extra
    };
    // A normal button click should not become a small gripper movement.
    // Neutral trigger (0.5) means "hold current position".
    if (this._uiButtonInteractions.size > 0) {
      controllerData.trigger = 0.5;
    }
    this.controllerData[hand] = controllerData;
  }

  /**
   * Send current controller data to the server (FramePacket + monotonic seq)
   */
  sendControllerData({ allowCalibrationNeutral = false } = {}) {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      return;
    }
    // Calibration samples are UI-only. A single neutral release frame is
    // allowed at the modal/capture boundary, but ordinary controller frames
    // (including action pulses) must not be emitted while it is active.
    if (this.wristPivotCalibrationActive && !allowCalibrationNeutral) return false;

    // FramePacket structure: { sequence, left: PosePacket, right: PosePacket }
    const payload = {
      action: this.currentAction,
      sequence: this.controllerSequence,
      left: this.controllerData.left,
      right: this.controllerData.right
    };

    try {
      this.socket.send(JSON.stringify(payload));
      this.controllerSequence += 1;
    } catch (error) {
      console.error('❌ Failed to send controller data:', error);
    }
  }

  beginWristPivotCapture(hand) {
    if (!['left', 'right'].includes(hand) || !this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) return false;
    this.cancelWristPivotCapture('replaced');
    this.setWristPivotCalibrationActive(true);
    const now = performance.now();
    // B6.1 physical-UX timing.  The three capture windows share one sample
    // set; only the state machine controls when collectWristPivotPose may
    // append to it.
    const c = this._wristPivotCapture = {
      hand,
      socket: this.socket,
      positions: [],
      rotations: [],
      lastSampleAt: null,
      phase: 1,
      totalPhases: 3,
      countdownStepMs: 1000,
      captureDurationMs: 5000,
      goDurationMs: 1000,
      // HOME is captured before the first gesture.  The only user-controlled
      // transitions after HOME are the selected controller's primary face
      // button (A on right, X on left); panel ray-click is never required.
      // HOME setup is an indefinite fresh-button wait. A/X deliberately
      // starts the existing 3/2/1/HOLD sequence once the user is ready.
      stage: 'set_home_wait',
      countdownValue: null,
      captureStartedAt: null,
      deadline: null,
      lastProgressAt: null,
      homePose: null,
      homeCaptured: false,
      latestWorldPose: null,
      latestWorldPoseAt: null,
      homeReadiness: null,
      homePulseTimer: null,
      homeInstructionNeedsRelease: !!this._wristPivotPrimaryButtonState?.get(hand),
    };
    this._wristPivotDebug(`begin hand=${hand} stage=set_home_wait held=${c.homeInstructionNeedsRelease}`);
    const emitProgress = (capture, t) => {
      const remainingMs = Math.max(0, capture.deadline - t);
      if (capture.lastProgressAt !== null && t - capture.lastProgressAt < 100 && remainingMs > 0) return;
      capture.lastProgressAt = t;
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-progress', {
        detail: {
          hand: capture.hand,
          phase: capture.phase,
          totalPhases: capture.totalPhases,
          stage: capture.stage,
          countdownValue: capture.countdownValue,
          remainingMs,
        }
      }));
    };
    const beginInstruction = (capture, phase) => this._beginWristPivotReadyWait(capture, phase);
    let startCaptureTimer = null;
    const beginHomeCountdown = (capture, t) => {
      this._stopWristPivotHomePulse(capture);
      capture.stage = 'home_countdown';
      capture.countdownValue = 3;
      capture.deadline = t + capture.countdownStepMs;
      capture.lastProgressAt = null;
      this._wristPivotDebug(`phase=0 stage=home_countdown hand=${capture.hand}`);
      this._playWristPivotCue(3);
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-countdown', {
        detail: { hand: capture.hand, phase: 0, totalPhases: capture.totalPhases, value: 3, remainingMs: capture.countdownStepMs, home: true }
      }));
    };
    c.beginHomeCountdown = beginHomeCountdown;
    const captureHome = (capture, t) => {
      this._stopWristPivotHomePulse(capture);
      if (!capture.homePose) {
        this.abortWristPivotCapture(capture.hand, 'tracking unavailable at HOME');
        return false;
      }
      capture.homeCaptured = true;
      capture.stage = 'home_hold';
      capture.countdownValue = 'HOLD';
      capture.deadline = t + 250;
      this._wristPivotDebug(`home_captured hand=${capture.hand} hold_ms=250`);
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-home-captured', {
        detail: { hand: capture.hand, position: capture.homePose.position.slice(), rotation: capture.homePose.rotation.slice() }
      }));
      this._playWristPivotCue('HOLD');
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-countdown', {
        detail: { hand: capture.hand, phase: 0, totalPhases: capture.totalPhases, value: 'HOLD', remainingMs: 250, home: true }
      }));
      return true;
    };
    const beginGo = (capture, t) => {
      this._stopWristPivotHomePulse(capture);
      // GO is still COUNTDOWN: no samples and no capture timer yet.
      capture.stage = 'go';
      capture.countdownValue = 'GO!';
      capture.deadline = t + capture.goDurationMs;
      capture.lastProgressAt = null;
      this._playWristPivotCue('GO');
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-go', {
        detail: { hand: capture.hand, phase: capture.phase, totalPhases: capture.totalPhases, remainingMs: capture.goDurationMs, stage: 'go' }
      }));
    };
    const beginCapture = (capture, t) => {
      // The full five-second sample window begins only after GO disappears.
      capture.stage = 'capture';
      capture.countdownValue = null;
      capture.lastSampleAt = null;
      capture.captureStartedAt = t;
      capture.deadline = t + capture.captureDurationMs;
      capture.lastProgressAt = null;
      this._wristPivotDebug(`phase=${capture.phase} stage=capture hand=${capture.hand}`);
      emitProgress(capture, t);
    };
    // HOME is a setup guide, not a capture containment region. Calibration
    // solves the controller-to-wrist pivot offset; during
    // correct wrist rotation the tracked controller origin sweeps through
    // space even while the anatomical wrist pivot stays approximately fixed.
    const countdownHomeValid = (capture, t) => {
      const pose = capture.latestWorldPose;
      const ageMs = capture.latestWorldPoseAt === null ? Infinity : Math.max(0, t - capture.latestWorldPoseAt);
      if (!capture.homePose || !pose || ageMs > WebSocketManager.WRIST_PIVOT_HOME_POSE_MAX_AGE_MS) return false;
      const a = capture.homePose.position;
      const b = pose.position;
      const distanceM = Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
      return Number.isFinite(distanceM)
        && distanceM <= WebSocketManager.WRIST_PIVOT_HOME_POSITION_TOLERANCE_M + Number.EPSILON;
    };
    const returnToReadyAfterHomeLoss = (capture) => {
      this._wristPivotDebug(`countdown_aborted_home_lost hand=${capture.hand} phase=${capture.phase}`);
      // This is a pre-capture abort, not a failed calibration. Discard the
      // pending deadline and require a fresh A/X press from READY_WAIT.
      beginInstruction(capture, capture.phase);
      this._publishWristPivotHomeReadiness(capture);
    };
    const captureTimerTick = () => {
      // A queued callback from a stopped/replaced capture must never operate
      // on the replacement session now stored on the manager.
      if (this._wristPivotCapture !== c) return;
      const capture = this._wristPivotCapture;
      if (!capture) return;
      const t = performance.now();
      if (capture.stage === 'capture' && (
        (capture.lastSampleAt === null
          ? t - capture.captureStartedAt > 350
          : t - capture.lastSampleAt > 350)
      )) {
        this.abortWristPivotCapture(capture.hand, 'tracking lost during capture');
        return;
      }
      // HOME is mandatory through 3/2/1/GO. The current XRFrame-derived pose
      // is checked every timer turn; capture intentionally has no HOME check.
      if (['countdown', 'go'].includes(capture.stage) && !countdownHomeValid(capture, t)) {
        returnToReadyAfterHomeLoss(capture);
        return;
      }
      if (capture.stage === 'home_countdown' && t >= capture.deadline) {
        if (capture.countdownValue > 1) {
          capture.countdownValue -= 1;
          capture.deadline = t + capture.countdownStepMs;
          capture.lastProgressAt = null;
          this._playWristPivotCue(capture.countdownValue);
          window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-countdown', {
            detail: { hand: capture.hand, phase: 0, totalPhases: capture.totalPhases, value: capture.countdownValue, remainingMs: capture.countdownStepMs, home: true }
          }));
        } else {
          captureHome(capture, t);
        }
      } else if (capture.stage === 'home_hold' && t >= capture.deadline) {
        // HOLD completes HOME setup; Gesture 1 READY is the next screen.
        beginInstruction(capture, 1);
      } else if (capture.stage === 'countdown' && t >= capture.deadline) {
        if (capture.countdownValue > 1) {
          capture.countdownValue -= 1;
          capture.deadline = t + capture.countdownStepMs;
          capture.lastProgressAt = null;
          this._playWristPivotCue(capture.countdownValue);
          window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-countdown', {
            detail: { hand: capture.hand, phase: capture.phase, totalPhases: capture.totalPhases, value: capture.countdownValue, remainingMs: capture.countdownStepMs }
          }));
        } else {
          beginGo(capture, t);
        }
      } else if (capture.stage === 'go' && t >= capture.deadline) {
        beginCapture(capture, t);
      } else if (capture.stage === 'capture' && t >= capture.deadline) {
        if (capture.phase < capture.totalPhases) {
          beginInstruction(capture, capture.phase + 1);
        } else {
          this._stopWristPivotCaptureTimer();
          window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-processing', {
            detail: { hand: capture.hand, totalPhases: capture.totalPhases }
          }));
          this.finishWristPivotCapture();
        }
      } else if (capture.stage === 'capture') {
        emitProgress(capture, t);
      }
    };
    startCaptureTimer = () => {
      if (this._wristPivotCapture !== c || this._wristPivotCaptureTimer !== null) return;
      this._wristPivotCaptureTimer = setInterval(captureTimerTick, 50);
    };
    c.restartCaptureTimer = startCaptureTimer;
    c.deadline = null;
    window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-started', {
      detail: { hand, phase: 0, totalPhases: 3, stage: 'set_home_wait', remainingMs: null, home: true }
    }));
    return true;
  }

  /** Enter an indefinite READY_WAIT until a fresh selected-hand A/X edge. */
  _beginWristPivotReadyWait(capture, phase) {
    capture.phase = phase;
    capture.stage = 'instruction';
    // Enter every READY_WAIT disarmed. The first observed release after the
    // transition arms the next rising edge, even if the controller's button
    // state was not sampled before this instruction event arrived.
    capture.homeInstructionNeedsRelease = true;
    capture.countdownValue = null;
    capture.deadline = null;
    capture.lastProgressAt = null;
    // This is an intentional indefinite wait. The capture timer remains alive
    // for countdown/capture deadlines, but has no deadline while READY_WAIT.
    this._wristPivotDebug(`phase=${phase} stage=instruction waiting_for_fresh_press hand=${capture.hand}`);
    window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-phase', {
      detail: { hand: capture.hand, phase, totalPhases: capture.totalPhases, stage: 'instruction', remainingMs: null }
    }));
    this._publishWristPivotHomeReadiness(capture);
  }

  /**
   * Normalize a controller pose supplied by the current XRFrame press path.
   * The timestamp is part of the contract: cached A-Frame/Object3D values are
   * never sufficient to enter a gesture countdown.
   */
  _normalizeWristPivotLivePose(pose) {
    if (!pose || typeof pose !== 'object') return null;
    const position = pose.position || pose.translation;
    const rotation = pose.rotation || pose.quaternion;
    const normalized = this._normalizeWristPivotPose(position, rotation);
    if (!normalized) return null;
    const capturedAt = Number(pose.capturedAt ?? pose.timestamp ?? pose.at);
    if (!Number.isFinite(capturedAt)) return null;
    const ageMs = performance.now() - capturedAt;
    if (ageMs < -50 || ageMs > WebSocketManager.WRIST_PIVOT_HOME_POSE_MAX_AGE_MS) return null;
    normalized.capturedAt = capturedAt;
    return normalized;
  }

  _evaluateWristPivotHomeReadiness(capture, livePose) {
    const toleranceM = WebSocketManager.WRIST_PIVOT_HOME_POSITION_TOLERANCE_M;
    const pose = this._normalizeWristPivotLivePose(livePose);
    let distanceM = null;
    let ready = false;
    let reason = 'MOVE BACK INTO THE BLUE BOX';
    if (capture?.homePose && pose) {
      const a = capture.homePose.position;
      const b = pose.position;
      distanceM = Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
      ready = Number.isFinite(distanceM) && distanceM <= toleranceM + Number.EPSILON;
    }
    return { ready, distanceM, toleranceM, reason, pose };
  }

  _enterWristPivotCountdown(capture, livePose) {
    if (!capture || capture.stage !== 'instruction' || ![1, 2, 3].includes(capture.phase)) return false;
    const readiness = this._evaluateWristPivotHomeReadiness(capture, livePose);
    if (!readiness.ready) {
      // Publish the same press-time result so a missing/stale XR pose cannot
      // be hidden by a still-fresh cached tick pose in the UI.
      this._publishWristPivotHomeReadiness(capture, livePose);
      this._wristPivotDebug(`ready_rejected hand=${capture.hand} phase=${capture.phase} distance_m=${readiness.distanceM ?? 'unavailable'} reason=${readiness.reason}`);
      return false;
    }
    const now = performance.now();
    this._stopWristPivotHomePulse(capture);
    capture.stage = 'countdown';
    capture.countdownValue = 3;
    capture.deadline = now + capture.countdownStepMs;
    capture.lastProgressAt = null;
    this._playWristPivotCue(3);
    window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-countdown', {
      detail: { hand: capture.hand, phase: capture.phase, totalPhases: capture.totalPhases, value: 3, remainingMs: capture.countdownStepMs }
    }));
    this._wristPivotDebug(`ready_accepted hand=${capture.hand} phase=${capture.phase}`);
    return true;
  }

  /**
   * Legacy panel API intentionally cannot advance calibration. Countdown
   * entry is owned exclusively by handleWristPivotPrimaryButton(), which is
   * called by the selected controller's fresh A/X rising edge with its
   * current XRFrame pose.
   */
  readyWristPivotCapture() {
    this._wristPivotDebug('ready_ignored reason=controller_rising_edge_required');
    return false;
  }

  /** Feed the latest raw tracked pose to the HOME-only visual guide. */
  updateWristPivotHomePose(hand, position, rotation) {
    const c = this._wristPivotCapture;
    if (!c || c.hand !== hand || c.homeCaptured || !['set_home_wait', 'home_countdown'].includes(c.stage)) return false;
    const pose = this._normalizeWristPivotPose(position, rotation);
    if (!pose) {
      c.homePose = null;
      c.latestWorldPose = null;
      c.latestWorldPoseAt = null;
      return false;
    }
    c.homePose = pose;
    c.latestWorldPose = pose;
    c.latestWorldPoseAt = performance.now();
    return true;
  }

  _normalizeWristPivotPose(position, rotation) {
    const values = [...(position || []), ...(rotation || [])].map(Number);
    if (values.length !== 7 || !values.every(Number.isFinite)) return null;
    const norm = Math.hypot(values[3], values[4], values[5], values[6]);
    if (!(norm > Number.EPSILON) || !Number.isFinite(norm)) return null;
    return { position: values.slice(0, 3), rotation: values.slice(3).map(v => v / norm) };
  }

  /** Feed current selected-controller WORLD pose for HOME readiness only. */
  updateWristPivotWorldPose(hand, position, rotation) {
    const c = this._wristPivotCapture;
    if (!c || c.hand !== hand) return false;
    const pose = this._normalizeWristPivotPose(position, rotation);
    if (!pose) {
      if (!c.homeCaptured && ['set_home_wait', 'home_countdown'].includes(c.stage)) c.homePose = null;
      c.latestWorldPose = null;
      c.latestWorldPoseAt = null;
      if (c.stage === 'instruction' && c.phase >= 1) this._publishWristPivotHomeReadiness(c);
      this._wristPivotDebug(`pose_unavailable hand=${hand} stage=${c.stage}`);
      return false;
    }
    c.latestWorldPose = pose;
    c.latestWorldPoseAt = performance.now();
    if (!c.homeCaptured && ['set_home_wait', 'home_countdown'].includes(c.stage)) c.homePose = pose;
    if (c.stage === 'instruction' && c.phase >= 1) this._publishWristPivotHomeReadiness(c);
    return true;
  }

  // Explicit alias for callers/tests that want to distinguish the live pose
  // from the immutable captured HOME pose.
  updateWristPivotCurrentWorldPose(hand, position, rotation) {
    return this.updateWristPivotWorldPose(hand, position, rotation);
  }

  /** Mark the live WORLD pose unavailable without touching the captured HOME. */
  clearWristPivotCurrentWorldPose(hand) {
    const c = this._wristPivotCapture;
    if (!c || c.hand !== hand) return false;
    c.latestWorldPose = null;
    c.latestWorldPoseAt = null;
    if (!c.homeCaptured && ['set_home_wait', 'home_countdown'].includes(c.stage)) c.homePose = null;
    if (c.stage === 'instruction' && c.phase >= 1) this._publishWristPivotHomeReadiness(c);
    this._wristPivotDebug(`pose_cleared hand=${hand} stage=${c.stage}`);
    return true;
  }

  _publishWristPivotHomeReadiness(capture, explicitLivePose = undefined) {
    if (!capture || capture.phase < 1 || capture.stage !== 'instruction') {
      return { ready: true, distanceM: null, toleranceM: WebSocketManager.WRIST_PIVOT_HOME_POSITION_TOLERANCE_M };
    }
    const toleranceM = WebSocketManager.WRIST_PIVOT_HOME_POSITION_TOLERANCE_M;
    let ready = false;
    let distanceM = null;
    let reason = 'MOVE BACK INTO THE BLUE BOX';
    const usingExplicitPose = explicitLivePose !== undefined;
    const poseAgeMs = usingExplicitPose
      ? null
      : (capture.latestWorldPoseAt === null
        ? Infinity
        : Math.max(0, performance.now() - capture.latestWorldPoseAt));
    const explicit = usingExplicitPose ? this._normalizeWristPivotLivePose(explicitLivePose) : null;
    const currentPose = usingExplicitPose ? explicit : capture.latestWorldPose;
    if (capture.homePose && currentPose
      && (usingExplicitPose || poseAgeMs <= WebSocketManager.WRIST_PIVOT_HOME_POSE_MAX_AGE_MS)) {
      const a = capture.homePose.position;
      const b = currentPose.position;
      distanceM = Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
      // Include one machine epsilon so an exact 5 cm axis-aligned return is
      // not rejected because Math.hypot rounded a boundary value upward.
      ready = Number.isFinite(distanceM) && distanceM <= toleranceM + Number.EPSILON;
    } else {
      reason = 'MOVE BACK INTO THE BLUE BOX';
    }
    const state = { ready, distanceM, toleranceM, reason };
    const previous = capture.homeReadiness;
    // A subtle discrete pulse starts immediately on an outside transition
    // (including the first unavailable/outside reading), then repeats while
    // the user remains outside during this pre-gesture wait. The timer is
    // stopped synchronously on re-entry and on every transition out of the
    // instruction state, so it cannot cross into countdown or capture.
    if (!state.ready) {
      if (!previous || previous.ready) {
        try {
          const requested = window.telerobotHaptics?.pulseCalibrationHome?.(capture.hand) === true;
          this._wristPivotDebug(`home_haptic_requested hand=${capture.hand} available=${requested}`);
        } catch (_) {
          this._wristPivotDebug(`home_haptic_requested hand=${capture.hand} available=false`);
        }
      }
      this._startWristPivotHomePulse(capture);
    } else {
      this._stopWristPivotHomePulse(capture);
    }
    const changed = !previous || previous.ready !== state.ready
      || (previous.distanceM === null) !== (state.distanceM === null);
    capture.homeReadiness = state;
    if (!previous || previous.ready !== state.ready
      || (previous.distanceM === null) !== (state.distanceM === null)) {
      this._wristPivotDebug(`home_readiness hand=${capture.hand} phase=${capture.phase} ready=${ready} distance_m=${distanceM ?? 'unavailable'} pose_age_ms=${poseAgeMs === null ? 'press' : (Number.isFinite(poseAgeMs) ? Math.round(poseAgeMs) : 'unavailable')}`);
    }
    if (changed) {
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-home-readiness', {
        detail: { hand: capture.hand, phase: capture.phase, ready, distanceM, toleranceM, reason }
      }));
    }
    return state;
  }

  /** Advance only on a fresh selected-hand A/X edge plus current XRFrame HOME. */
  handleWristPivotPrimaryButton(hand, currentLivePose = null) {
    const c = this._wristPivotCapture;
    if (!c || c.hand !== hand || !['set_home_wait', 'instruction'].includes(c.stage)) {
      this._wristPivotDebug(`primary_ignored hand=${hand} reason=no_instruction_state`);
      return false;
    }
    if (c.homeInstructionNeedsRelease) {
      this._wristPivotDebug(`primary_ignored hand=${hand} reason=release_required`);
      return false;
    }
    if (c.stage === 'set_home_wait') {
      // Prefer the press-time XRFrame pose, while retaining the latest pose
      // from the selected controller tick as a fallback for the same edge.
      const pose = this._normalizeWristPivotLivePose(currentLivePose);
      if (pose) {
        c.latestWorldPose = pose;
        c.latestWorldPoseAt = performance.now();
        c.homePose = pose;
      }
      if (!c.homePose) {
        this._wristPivotDebug(`primary_ignored hand=${hand} reason=home_pose_unavailable`);
        return false;
      }
      c.beginHomeCountdown?.(c, performance.now());
      c.restartCaptureTimer?.();
      return true;
    }
    if (!c.homeCaptured) return false;
    return this._enterWristPivotCountdown(c, currentLivePose);
  }

  setWristPivotPrimaryButtonState(hand, pressed) {
    if (!this._wristPivotPrimaryButtonState) this._wristPivotPrimaryButtonState = new Map();
    this._wristPivotPrimaryButtonState.set(hand, !!pressed);
    const c = this._wristPivotCapture;
    if (c && c.hand === hand) {
      if (!pressed) c.homeInstructionNeedsRelease = false;
      // A sampled pressed state that appears after entering instruction is a
      // held-button condition, not a fresh edge. The controller's rising-edge
      // handler runs before this setter for the accepted press, so a genuine
      // edge is still allowed to transition exactly once.
      if (pressed && c.stage === 'instruction' && !c.homeInstructionNeedsRelease) {
        c.homeInstructionNeedsRelease = true;
      }
    }
    this._wristPivotDebug(`primary_state hand=${hand} pressed=${!!pressed}`);
  }

  collectWristPivotPose(hand, position, rotation) {
    const c = this._wristPivotCapture; if (!c || c.hand !== hand || c.stage !== 'capture') return false;
    if (performance.now() >= c.deadline) return false;
    const values = [...(position || []), ...(rotation || [])].map(Number);
    if (values.length !== 7 || !values.every(Number.isFinite)) {
      this.abortWristPivotCapture(hand, 'invalid tracked pose');
      return false;
    }
    const norm = Math.hypot(values[3], values[4], values[5], values[6]);
    if (!(norm > Number.EPSILON) || !Number.isFinite(norm)) {
      this.abortWristPivotCapture(hand, 'invalid tracked orientation');
      return false;
    }
    c.positions.push(values.slice(0, 3)); c.rotations.push(values.slice(3).map(v => v / norm)); c.lastSampleAt = performance.now(); return true;
  }

  finishWristPivotCapture() {
    const c = this._wristPivotCapture; if (!c) return false; this._stopWristPivotCaptureTimer(); this._stopWristPivotHomePulse(c); this._wristPivotCapture = null;
    if (!c.positions.length || c.lastSampleAt === null || performance.now() - c.lastSampleAt > 350) {
      this.setWristPivotCalibrationActive(false);
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-failed', { detail: { hand: c.hand, reason: 'tracking lost during capture' } }));
      return false;
    }
    if (this.socket !== c.socket || !c.socket || c.socket.readyState !== WebSocket.OPEN) {
      this.setWristPivotCalibrationActive(false);
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-failed', { detail: { hand: c.hand, reason: 'WebSocket changed during capture' } }));
      return false;
    }
    try {
      c.socket.send(JSON.stringify({ type: 'wrist_pivot_calibrate', hand: c.hand, positions: c.positions, rotations: c.rotations }));
      this.setWristPivotCalibrationActive(false);
      return true;
    } catch (error) {
      this.setWristPivotCalibrationActive(false);
      window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-failed', { detail: { hand: c.hand, reason: 'could not send calibration payload' } }));
      return false;
    }
  }
  abortWristPivotCapture(hand = null, reason = 'capture aborted') {
    const c = this._wristPivotCapture;
    if (!c || (hand && c.hand !== hand)) return false;
    this._stopWristPivotCaptureTimer();
    this._stopWristPivotHomePulse(c);
    this._wristPivotCapture = null;
    this.setWristPivotCalibrationActive(false);
    window.dispatchEvent(new CustomEvent('telerobot-wrist-pivot-capture-failed', { detail: { hand: c.hand, reason } }));
    return true;
  }
  cancelWristPivotCapture() { const c = this._wristPivotCapture; this._stopWristPivotCaptureTimer(); this._stopWristPivotHomePulse(c); this._wristPivotCapture = null; }
  _playWristPivotCue(cue) {
    // Web Audio is deliberately best-effort.  Headset/browser autoplay policy
    // may reject construction or resume; that must never abort visual timing.
    try {
      const AudioContext = window.AudioContext || window.webkitAudioContext;
      if (!AudioContext) return false;
      if (!this._wristPivotAudioContext) this._wristPivotAudioContext = new AudioContext();
      const audio = this._wristPivotAudioContext;
      if (audio.state === 'suspended' && typeof audio.resume === 'function') {
        const resumed = audio.resume();
        if (resumed && typeof resumed.catch === 'function') resumed.catch(() => {});
      }
      const oscillator = audio.createOscillator();
      const gain = audio.createGain();
      const go = cue === 'GO';
      const start = audio.currentTime;
      oscillator.type = 'sine';
      oscillator.frequency.setValueAtTime(go ? 880 : 440, start);
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(go ? 0.22 : 0.12, start + 0.01);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + (go ? 0.26 : 0.10));
      oscillator.connect(gain);
      gain.connect(audio.destination);
      oscillator.start(start);
      oscillator.stop(start + (go ? 0.28 : 0.12));
      return true;
    } catch (error) {
      return false;
    }
  }
  _wristPivotDebug(message) {
    try { console.debug(`[calibration] ${message}`); } catch (_) { /* optional */ }
  }
  setWristPivotCalibrationActive(active) {
    const enabled = active === true;
    if (enabled === this.wristPivotCalibrationActive) return false;
    this.wristPivotCalibrationActive = enabled;
    if (enabled) {
      // Clear an already queued action before releasing the current pose so a
      // stale pulse cannot cross into the calibration modal.
      this.clearPendingAction();
      try {
        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
          this.socket.send(JSON.stringify({ type: 'wrist_pivot_calibration_active' }));
        }
      } catch (error) {
        // The ordinary connection/ownership handlers report transport loss.
      }
      this.neutralizeControllerData();
      this.sendControllerData({ allowCalibrationNeutral: true });
    } else {
      // A direct controller gesture or an already-pending UI pulse must not
      // survive the calibration boundary into the next live frame.
      this.clearPendingAction();
      try {
        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
          this.socket.send(JSON.stringify({ type: 'wrist_pivot_calibration_inactive' }));
        }
      } catch (error) {
        // Best effort; disconnect/ownership handlers remain fail-closed.
      }
      this.sendNeutralControllerHandshake({ resetSequence: false });
    }
    return true;
  }
  setMappingEditorActive(active) {
    // Suspend/resume robot teleoperation for the Custom Controller Mapping
    // sub-page. Mirrors the wristPivotCalibrationActive ownership pattern
    // (manager-owned boolean, panel-owned transitions) but sends no wire
    // messages: the suspension is page-local (neutralize + the
    // controller-axes force-release gate), so no backend protocol change.
    // Enabling clears a queued action pulse and neutralizes stored state so
    // a pre-open hold cannot leak a moving frame; the existing
    // requireFreshEngage latch (armed by the force-release) keeps the page
    // released/rearmed after exit until a fresh Clutch press. Returns
    // whether the flag changed.
    const enabled = active === true;
    if (enabled === this.mappingEditorActive) return false;
    this.mappingEditorActive = enabled;
    if (enabled) {
      this.clearPendingAction();
      this.neutralizeControllerData();
    } else {
      this.clearPendingAction();
    }
    return true;
  }
  _startWristPivotHomePulse(capture) {
    if (capture.homePulseTimer !== null) return;
    capture.homePulseTimer = setInterval(() => {
      if (this._wristPivotCapture !== capture || capture.stage !== 'instruction'
        || capture.phase < 1 || !capture.homeReadiness || capture.homeReadiness.ready) {
        this._stopWristPivotHomePulse(capture);
        return;
      }
      let requested = false;
      try { requested = window.telerobotHaptics?.pulseCalibrationHome?.(capture.hand) === true; } catch (_) { /* optional */ }
      this._wristPivotDebug(`home_haptic_requested hand=${capture.hand} available=${requested} repeat=true`);
    }, 600);
  }

  _stopWristPivotHomePulse(capture) {
    if (capture && capture.homePulseTimer !== null) {
      clearInterval(capture.homePulseTimer);
      capture.homePulseTimer = null;
    }
  }

  _stopWristPivotCaptureTimer() { if (this._wristPivotCaptureTimer !== null) { clearInterval(this._wristPivotCaptureTimer); this._wristPivotCaptureTimer = null; } }
  saveWristPivotCalibration(hand) { if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) return false; this.socket.send(JSON.stringify({ type: 'wrist_pivot_calibration_save', hand })); return true; }
  clearWristPivotCalibration(hand) { if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) return false; this.socket.send(JSON.stringify({ type: 'wrist_pivot_calibration_clear', hand })); return true; }

  /**
   * Validate one per-hand pivot record without substituting another hand.
   * Returns a fresh finite [x, y, z] metre array, or null for
   * missing/malformed/wrong-shape/NaN/Inf/non-number input.
   */
  _validWristPivotOffset(record) {
    const value = record && record.offset_m;
    if (!Array.isArray(value) || value.length !== 3) return null;
    const offset = value.map(Number);
    if (offset.length !== 3 || !offset.every((item) => Number.isFinite(item))) return null;
    return offset;
  }

  /**
   * Normalize a wrist-pivot mode to the canonical Off/On token.
   * Mirrors normalize_wrist_pivot_mode on the backend: True/"On"/"true"/
   * "Full" map to "On"; False/"Off"/None/missing/"Roll Only"/anything
   * invalid maps to "Off" (safe tolerant fallback).
   * @param {*} value - raw mode value from any read edge
   * @returns {string} one of "Off", "On"
   */
  static normalizeWristPivotMode(value) {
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
   * Effective per-hand pivot config for the live teleop path.
   * Canonical rule: Natural Arc On forces pivot effective Off. Otherwise
   * effective = normalized mode != Off (applied server state) AND a valid
   * calibration for THAT hand. Anything else yields offset null, which
   * the caller must treat as the exact baseline path. The key carries the
   * effective mode plus the arc exclusion state, so an Arc toggle mid-grip
   * relatches to the current pose with an exact zero-delta frame like the
   * offset-change path.
   * @param {string} hand - 'left' or 'right'
   * @returns {{mode: string, offset: number[]|null, key: string}}
   */
  getEffectiveWristPivotConfig(hand) {
    const arcOn = !!(this.runtimeSettings
      && this.runtimeSettings.natural_wrist_arc === 'On');
    let mode = WebSocketManager.normalizeWristPivotMode(this.runtimeSettings
      && this.runtimeSettings.wrist_pivot_compensation);
    if (arcOn) mode = 'Off';
    const offset = mode !== 'Off' ? this._validWristPivotOffset(
      (this.wristPivotCalibrations || {})[hand]
    ) : null;
    const key = `${mode}|arc:${arcOn ? 'On' : 'Off'}|${hand}|${offset ? offset.join(',') : 'none'}`;
    return { mode, offset, key };
  }

  /**
   * Send live runtime control settings to the backend.
   * @param {string} workspaceScale - "1:1 (Normal)" or "2:1 (Delicate)"
   * @param {string} gripperTriggerMode - "Press Trigger to Close" or "Press Trigger to Open"
   */
  sendRuntimeSettings(workspaceScale, gripperTriggerMode, motionSmoothing = 'Balanced', gripperSpeedMode = 'Normal', clamps = {}, wristPivotCompensation = 'Off', naturalWristArc = 'Off', controlScheme = undefined, controlBindings = undefined) {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      console.warn('⚠️ Cannot send runtime settings: WebSocket not connected');
      return false;
    }

    // Canonical exclusion: the payload never sends Arc On + Pivot On.
    const arc = naturalWristArc === 'On' ? 'On' : 'Off';
    let pivot = WebSocketManager.normalizeWristPivotMode(wristPivotCompensation);
    if (arc === 'On') pivot = 'Off';
    const payload = {
      type: 'runtime_settings',
      workspace_scale: workspaceScale,
      gripper_trigger_mode: gripperTriggerMode,
      motion_smoothing: motionSmoothing,
      gripper_speed_mode: gripperSpeedMode,
      wrist_pivot_compensation: pivot,
      natural_wrist_arc: arc
    };
    if (clamps && typeof clamps.joint_movement_clamp === 'string') {
      payload.joint_movement_clamp = clamps.joint_movement_clamp;
      payload.joint_movement_clamp_custom_deg = Number(clamps.joint_movement_clamp_custom_deg);
      payload.end_effector_movement_clamp = clamps.end_effector_movement_clamp;
      // WebXR displays millimetres; the shared runtime contract remains cm.
      payload.end_effector_movement_clamp_custom_cm = Number(clamps.end_effector_movement_clamp_custom_mm) / 10;
    }
    // B7 Phase A: optional trailing controller-mapping fields. Included only
    // when defined so existing callers keep the exact previous packet shape.
    // The runtimeSettings cache keeps these keys automatically: both the
    // runtime_settings_state (full replace) and runtime_settings_ack (merge)
    // onmessage handlers spread the whole message object.
    if (controlScheme !== undefined) {
      payload.control_scheme = controlScheme;
    }
    if (controlBindings !== undefined) {
      payload.control_bindings = controlBindings;
    }

    try {
      this.socket.send(JSON.stringify(payload));
      console.log('⚙️ Runtime settings sent from VR UI:', payload);
      return true;
    } catch (error) {
      console.error('❌ Failed to send runtime settings:', error);
      return false;
    }
  }

  /**
   * Clear any pending action pulse (defense-in-depth against stale pulses
   * surviving a continuity-loss / rearm boundary). Does not alter normal
   * pulse timing when no clearing occurs.
   */
  clearPendingAction() {
    if (this._pendingActionTimer !== null && this._pendingActionTimer !== undefined) {
      clearTimeout(this._pendingActionTimer);
      this._pendingActionTimer = null;
    }
    const resolve = this._pendingActionResolve;
    this._pendingActionResolve = null;
    this.currentAction = 'none';
    this.actionLocked = false;
    // Settle a cleared pulse promptly so awaiters (e.g. the Reset button
    // path) re-enable via finally instead of hanging until reload. Resolve
    // (not reject): fire-and-forget callers only attach .catch(), so a
    // resolution triggers no action side effects and no unhandled rejection.
    if (typeof resolve === 'function') {
      resolve({ cleared: true });
    }
  }

  // B5 TEMPORARY TEST TOOL (remove after B5 physical validation) — STUTTER-TEST-TOOL
  /**
   * Temporary stutter toggle: 5 s countdown, then repeated ~1 s abnormal
   * controller-socket drops (raw close, no disconnect marker) each followed
   * by a reconnect through the normal connect() path. Physical validation
   * only; sends no action and never touches AR/recording/settings.
   * @returns {boolean} - Whether the tool is still active after this press
   */
  toggleStutterTest() {
    if (this._stutterActive) {
      // Countdown cancel and between-cycle stop are immediate (nothing is in
      // flight). A mid-cycle press finishes the current reconnect safely,
      // then stops with no further cycles.
      if (this._stutterPhase === 'countdown' || this._stutterPhase === 'between') {
        this._stutterStopAll('Stutter test: stopped');
      } else {
        this._stutterStopping = true;
        this._stutterEmitStatus('Stutter test: stopping after this cycle...');
      }
      return this._stutterActive;
    }
    if (!this.isConnected) {
      this._stutterEmitStatus('Stutter test: not connected');
      return false;
    }
    this._stutterActive = true;
    this._stutterStopping = false;
    this._stutterPhase = 'countdown';
    this._stutterCountdownLeft = this._stutterCountdownTotalS;
      this._stutterEmitStatus(`Stutter starts in ${this._stutterCountdownLeft}...`);
    this._stutterLater(() => this._stutterCountdownTick(), 1000);
    return true;
  }

  /** @returns {boolean} Whether the temporary stutter loop is currently active */
  isStutterTestActive() {
    return this._stutterActive === true;
  }

  /** Schedule a tool-owned timer; every id is tracked for one-shot cancel. */
  _stutterLater(fn, ms) {
    const id = setTimeout(() => {
      this._stutterTimers = this._stutterTimers.filter((timer) => timer !== id);
      fn();
    }, ms);
    this._stutterTimers.push(id);
    return id;
  }

  /** Cancel every tool-owned timer without touching any other timer. */
  _stutterClearTimers() {
    for (const id of this._stutterTimers) {
      try { clearTimeout(id); } catch (error) { /* best-effort cancel */ }
    }
    this._stutterTimers = [];
  }

  /** Publish tool status for the panel; the ONLY event this tool dispatches. */
  _stutterEmitStatus(text) {
    try {
      window.dispatchEvent(new CustomEvent('telerobot-stutter-test-status', { detail: text }));
    } catch (error) { /* status is best-effort; the loop state is authoritative */ }
  }

  /** One 1 s countdown step; the drop cycle begins after the fifth tick. */
  _stutterCountdownTick() {
    if (!this._stutterActive || this._stutterStopping) return;
    if (!this.isConnected) {
      this._stutterStopAll('Stutter test: not connected — stopped');
      return;
    }
    this._stutterCountdownLeft -= 1;
    if (this._stutterCountdownLeft > 0) {
    this._stutterEmitStatus(`Stutter starts in ${this._stutterCountdownLeft}...`);
      this._stutterLater(() => this._stutterCountdownTick(), 1000);
      return;
    }
    this._stutterBeginCycle();
  }

  /** Drop the controller socket with a RAW close (abnormal-loss path). */
  _stutterBeginCycle() {
    if (!this._stutterActive) return;
    if (this._stutterStopping) {
      this._stutterStopAll('Stutter test: stopped');
      return;
    }
    const socket = this.socket;
    if (!this.isConnected || !socket) {
      this._stutterStopAll('Stutter test: not connected — stopped');
      return;
    }
    this._stutterPhase = 'dropping';
    // Clear a live pulse first so no stale action can ride the loss boundary.
    this.clearPendingAction();
    // Raw transport close ONLY: no {type:"disconnect"} marker is sent and
    // prepareIntentionalDisconnect is never called (so the server releases
    // with notify_loss=True and controllerInputSuppressed stays false).
    try {
      socket.close();
    } catch (error) { /* a failed close still proceeds to the reconnect wait */ }
    this._stutterEmitStatus('Simulated outage...');
    this._stutterLater(() => this._stutterReconnect(), this._stutterDropWaitMs);
  }

  /** Reconnect through the NORMAL connect() path (reset + neutral handshake). */
  _stutterReconnect() {
    if (!this._stutterActive) return;
    this._stutterPhase = 'reconnecting';
    this._stutterEmitStatus('Reconnecting...');
    try {
      const attempt = this.connect();
      if (attempt && typeof attempt.catch === 'function') {
        attempt.catch(() => { /* failure surfaces via the poll cap below */ });
      }
    } catch (error) { /* failure surfaces via the poll cap below */ }
    this._stutterReconnectPolls = 0;
    this._stutterLater(() => this._stutterPollReconnect(), this._stutterReconnectPollMs);
  }

  /** Wait (poll, capped) for the reconnect; fail-stop permanently on timeout. */
  _stutterPollReconnect() {
    if (!this._stutterActive) return;
    if (this.isConnected) {
      if (this._stutterStopping) {
        this._stutterStopAll('Stutter test: stopped');
        return;
      }
      this._stutterPhase = 'between';
      this._stutterEmitStatus('TEST: Stutter — ON — connected interval');
      this._stutterLater(() => this._stutterBeginCycle(), this._stutterBetweenCyclesMs);
      return;
    }
    this._stutterReconnectPolls += 1;
    if (this._stutterReconnectPolls * this._stutterReconnectPollMs >= this._stutterReconnectCapMs) {
      // NO aggressive retry: stay safely disconnected for a manual reconnect.
      this._stutterStopAll('Stutter test: reconnect failed — stopped; reconnect manually.');
      return;
    }
    this._stutterLater(() => this._stutterPollReconnect(), this._stutterReconnectPollMs);
  }

  /** Permanent stop: cancel all tool timers, return to idle, report status. */
  _stutterStopAll(text) {
    this._stutterClearTimers();
    this._stutterActive = false;
    this._stutterStopping = false;
    this._stutterPhase = 'idle';
    this._stutterCountdownLeft = 0;
    this._stutterReconnectPolls = 0;
    this._stutterEmitStatus(text);
  }
  // STUTTER-TEST-TOOL:end

  /**
   * Trigger an action for a specified duration
   * @param {string} action - One of the supported backend action pulses
   * @param {number} durationMs - Duration in milliseconds to keep action active
   * @returns {Promise<void>} - Resolves when action period is complete
   */
  triggerAction(action, durationMs = 500) {
    return new Promise((resolve, reject) => {
      if (this.wristPivotCalibrationActive) {
        console.warn('⏳ Calibration active, ignoring action:', action);
        reject(new Error('Calibration active'));
        return;
      }
      // Mapping-editor suspension owns controller output for the duration
      // of the sub-page; action pulses (e.g. a thumbstick-click reset held
      // into the editor) must not cross into or out of it.
      if (this.mappingEditorActive) {
        console.warn('⏳ Mapping editor active, ignoring action:', action);
        reject(new Error('Mapping editor active'));
        return;
      }
      if (this.actionLocked) {
        console.warn('⏳ Action locked, ignoring:', action);
        reject(new Error('Action locked'));
        return;
      }

      const validActions = ['reset', 'start_episode', 'stop_episode', 'discard_episode', 'save_dataset'];
      if (!validActions.includes(action)) {
        console.error('❌ Invalid action:', action);
        reject(new Error('Invalid action: ' + action));
        return;
      }

      this.actionLocked = true;
      this.currentAction = action;
      if (action === 'reset' && this.datasetState.recording) {
        window.dispatchEvent(new CustomEvent('telerobot-recording-stop-requested'));
      }
      console.log(`🎬 Action triggered: ${action}`);

      this._pendingActionResolve = resolve;
      this._pendingActionTimer = setTimeout(() => {
        this._pendingActionTimer = null;
        this._pendingActionResolve = null;
        this.currentAction = 'none';
        this.actionLocked = false;
        this.requestDatasetState();
        console.log(`🎬 Action complete: ${action}`);
        resolve();
      }, durationMs);
    });
  }
}

// Global singleton instance
window.webSocketManager = new WebSocketManager();
