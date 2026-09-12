/**
 * WebSocket Manager
 * Handles connection to the VR headset server and sends controller data
 */
class WebSocketManager {
  // Connection status constants
  static STATUS_DISCONNECTED = 'disconnected';
  static STATUS_CONNECTING = 'connecting';
  static STATUS_CONNECTED = 'connected';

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
          this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
          // B5 audit hardening: drop a live pulse on unexpected close.
          this.clearPendingAction();
          this._stopDatasetStatePolling();
          this.socket = null;
        };

        socket.onerror = (error) => {
          if (this.socket !== socket) return;
          console.error('❌ WebSocket error:', error);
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
              window.dispatchEvent(new CustomEvent('telerobot-runtime-settings', { detail: message }));
              return;
            }
            if (message && message.type === 'runtime_settings_ack') {
              window.dispatchEvent(new CustomEvent('telerobot-runtime-settings-ack', { detail: message }));
              return;
            }
            if (message && message.type === 'controller_rearm_required') {
              // Policy takeover/release can force a re-arm while this socket
              // remains open. Preserve the current sequence namespace; only a
              // brand-new connection starts at zero.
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

  clearUiButtonInteractions() {
    this._uiButtonInteractions.clear();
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
    return this.sendControllerData();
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
    if (this.controllerInputSuppressed) {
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
  sendControllerData() {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      return;
    }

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

  /**
   * Send live runtime control settings to the backend.
   * @param {string} workspaceScale - "1:1 (Normal)" or "2:1 (Delicate)"
   * @param {string} gripperTriggerMode - "Press Trigger to Close" or "Press Trigger to Open"
   */
  sendRuntimeSettings(workspaceScale, gripperTriggerMode, motionSmoothing = 'Balanced', gripperSpeedMode = 'Normal', clamps = {}) {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      console.warn('⚠️ Cannot send runtime settings: WebSocket not connected');
      return false;
    }

    const payload = {
      type: 'runtime_settings',
      workspace_scale: workspaceScale,
      gripper_trigger_mode: gripperTriggerMode,
      motion_smoothing: motionSmoothing,
      gripper_speed_mode: gripperSpeedMode
    };
    if (clamps && typeof clamps.joint_movement_clamp === 'string') {
      payload.joint_movement_clamp = clamps.joint_movement_clamp;
      payload.joint_movement_clamp_custom_deg = Number(clamps.joint_movement_clamp_custom_deg);
      payload.end_effector_movement_clamp = clamps.end_effector_movement_clamp;
      // WebXR displays millimetres; the shared runtime contract remains cm.
      payload.end_effector_movement_clamp_custom_cm = Number(clamps.end_effector_movement_clamp_custom_mm) / 10;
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
