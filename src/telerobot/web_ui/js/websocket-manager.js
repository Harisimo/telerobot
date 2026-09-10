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
          this._stopDatasetStatePolling();
          this.socket = null;
        };

        socket.onerror = (error) => {
          if (this.socket !== socket) return;
          console.error('❌ WebSocket error:', error);
          this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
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
    this.neutralizeControllerData();
  }

  handleUnsupportedAr() {
    this.handleArSessionLoss();
  }

  handleArSessionLoss() {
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
      
      setTimeout(() => {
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
