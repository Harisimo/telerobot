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
    // Custom Controller Mapping sub-page suspension (see
    // setMappingEditorActive): while the editor is open, robot teleoperation
    // is suspended for every scheme (updateControllerData neutralizes, the
    // controller-axes sample gate force-releases). Owned here, set by the
    // panel entry/exit hooks, read by controller-axes. Keyed on the editor
    // being open, NOT on the draft, so a connection change with the editor
    // open keeps the suspension.
    this.mappingEditorActive = false;
    // Authoritative applied runtime settings as pushed by the server
    // (on_observation_received on connect + publish_runtime_settings_state on
    // change). Stored here so the live teleop path can read the applied
    // settings without duplicating storage.
    this.runtimeSettings = {};
    
    // Store controller data
    this.controllerData = {
      left: null,
      right: null
    };
    // Monotonic per-WebSocket FramePacket sequence.  The backend rejects
    // duplicate/out-of-order packets before they can affect ownership/input.
    this.controllerSequence = 0;
    // D3C manager-level frame coalescing: one pending two-hand frame at a
    // time.  Object { frameTime, hands:Set, socket, microtaskQueued:boolean }
    // or null.  Payloads are always built at send time from controllerData
    // (latest-wins); this only decides WHEN sendControllerData runs.
    this._pendingFrameSend = null;
    this._d1bSampleTimes = { left: null, right: null };
    this._d1bLastSentRot = { left: null, right: null };
    this._d1bSendAt = null;
    this._d1bRecords = [];
    this._d1bEnabled = false;
    // D3 input-cadence diagnostics (diagnostic-only; gated on the D1 flag and
    // active only while a D1 capture is recording). Bounded rings; no
    // per-frame console/DOM/socket writes outside the scheduled probes.
    this._d3Admitted = { left: [], right: [] };
    this._d3Probes = [];
    this._d3PendingProbes = {};
    this._d3ProbeCount = 0;
    this._d3ProbeTimers = [];
    this._d3SendCount = 0;
    this._d3SameFrameSends = 0;
    this._installD1bDiagnostics();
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
      this._cancelPendingCoalescedSend();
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
          this._cancelPendingCoalescedSend();
          this._setConnectionStatus(WebSocketManager.STATUS_DISCONNECTED);
          // B5 audit hardening: drop a live pulse on unexpected close.
          this.clearPendingAction();
          this._stopDatasetStatePolling();
          this.socket = null;
        };

        socket.onerror = (error) => {
          if (this.socket !== socket) return;
          console.error('❌ WebSocket error:', error);
          this._cancelPendingCoalescedSend();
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
                this._cancelPendingCoalescedSend();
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
            if (message && message.type === 'd3_pong') {
              // NTP-style clock probe reply: diagnostic-only, handled while
              // a D1 capture is recording; never touches control state.
              try { this._d3HandlePong(message); } catch (_) { /* never break dispatch */ }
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
            if (message && message.type === 'teleop_telemetry') {
              // Server-computed teleop performance + capture status for the
              // Testing tab. Display-only: the panel caches the last valid
              // sample and never computes timing itself.
              window.dispatchEvent(new CustomEvent('telerobot-teleop-telemetry', { detail: message }));
              return;
            }
            if (message && message.type === 'teleop_capture_ack') {
              // Narrow capture-relay acknowledgement (display/diagnostics
              // only; Testing-tab truth flows through teleop_telemetry).
              window.dispatchEvent(new CustomEvent('telerobot-teleop-capture-ack', { detail: message }));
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
    this._cancelPendingCoalescedSend();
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
    this._cancelPendingCoalescedSend();
    this.controllerInputSuppressed = true;
    this.clearPendingAction();
    this.neutralizeControllerData();
  }

  handleUnsupportedAr() {
    this.handleArSessionLoss();
  }

  handleArSessionLoss() {
    this._cancelPendingCoalescedSend();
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

  /** D3C: drop a pending coalesced frame without sending. Idempotent. */
  _cancelPendingCoalescedSend() {
    try { this._pendingFrameSend = null; } catch (_) { /* never affect input */ }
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
      buttonB: false,
      // E1: neutral handshakes always carry precision OFF.
      precision: false
    });
    this.controllerData.left = neutral();
    this.controllerData.right = neutral();
  }

  /** Send sequence zero as the explicit post-connect neutral/rearm packet. */
  sendNeutralControllerHandshake({ resetSequence = true } = {}) {
    if (resetSequence) this.controllerSequence = 0;
    this.neutralizeControllerData();
    // E1 lifecycle boundary (connect, server rearm, intentional
    // disconnect): the session-global precision mode resets to OFF. Held
    // precision inputs cannot synthesize a toggle afterwards (the resolver
    // edge requires a fresh false->true transition).
    try {
      const api = (typeof TelerobotBindings !== 'undefined' && TelerobotBindings)
        || (typeof window !== 'undefined' && window && window.TelerobotBindings)
        || null;
      if (api && typeof api.resetPrecisionState === 'function') {
        api.resetPrecisionState();
      }
    } catch (_) { /* precision reset is best-effort */ }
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
  updateControllerData(hand, pos, rot, joystickX = 0, enabled = false, extra = {}, frameTime = null) {
    if (this._d1bEnabled) {
      this._d1bSampleTimes[hand] = performance.now();
      try { this._d3RecordAdmission(hand); } catch (_) { /* diagnostics cannot affect input */ }
    }
    // Mapping-editor suspension neutralizes exactly like the disconnect
    // path (enabled=false, gripper hold-neutral, zero roll), but
    // frames still flow so the robot holds the neutral pose while the
    // operator edits. UI raycast/buttons are unaffected (separate path).
    // NOTE (D3C): this branch falls through to the coalescing logic below so
    // neutral packets flow at the coalesced rate; arg-less/non-finite callers
    // still return here exactly as before (caller sends synchronously).
    if (this.controllerInputSuppressed || this.mappingEditorActive) {
      this.controllerData[hand] = {
        pos: [0, 0, 0],
        rot: [0, 0, 0, 1],
        joystickX: 0,
        enabled: false,
        // Keep the gripper at its current position while disconnecting.
        trigger: 0.5,
        buttonA: false,
        buttonB: false,
        // E1: suspended/disconnect frames carry precision OFF.
        precision: false
      };
    } else {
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
    // Legacy path: arg-less and non-finite frameTime callers keep byte-for-
    // byte today's behavior (store above, then the caller sends synchronously).
    if (!Number.isFinite(frameTime)) {
      return;
    }
    // D3C coalescing: at most one combined FramePacket per frameTime token.
    // Payloads are built at send time (latest-wins per hand); this only
    // decides when sendControllerData runs. Diagnostics must never affect
    // input, so everything here is guarded.
    try {
      const pending = this._pendingFrameSend;
      if (!pending || pending.frameTime !== frameTime) {
        // New frame: flush a leftover single-hand pending frame first so the
        // surviving hand's sample still flows (send clears the old pending,
        // even when a gate suppresses the packet).
        if (pending) {
          try { this.sendControllerData(); } catch (_) { /* never break input */ }
        }
        const next = {
          frameTime,
          hands: new Set([hand]),
          socket: this.socket,
          microtaskQueued: false
        };
        this._pendingFrameSend = next;
        // Single-hand frames flush on the microtask fallback below; two-hand
        // frames send synchronously once both hands arrive.
        try {
          if (typeof queueMicrotask === 'function') {
            next.microtaskQueued = true;
            const seen = next;
            queueMicrotask(() => {
              try {
                if (this._pendingFrameSend !== seen) return;
                if (!this.isConnected) { this._pendingFrameSend = null; return; }
                if (this.socket !== seen.socket) { this._pendingFrameSend = null; return; }
                if (!seen.socket || seen.socket.readyState !== WebSocket.OPEN) {
                  this._pendingFrameSend = null;
                  return;
                }
                this.sendControllerData();
              } catch (_) { /* diagnostics/transport must never break input */ }
            });
          }
        } catch (_) { /* scheduling must never break input */ }
      } else if (!pending.hands.has(hand)) {
        pending.hands.add(hand);
        if (pending.hands.size >= 2) {
          this.sendControllerData();
        }
      }
      // Same hand twice on one frame: keep the latest cache (stored above),
      // send once via the scheduled fallback.
    } catch (_) { /* coalescing must never break input */ }
  }

  _installD1bDiagnostics() {
    const manager = this;
    // Truthful capability gating: the capture API exists only when the
    // backend-injected, read-only diagnostics flag is on. Debug OFF leaves
    // window.__telerobotD1B undefined so no rings populate and no capture
    // requests can run.
    if (!this._d3DiagnosticsEnabled()) {
      try { delete window.__telerobotD1B; } catch (_) { /* leave absent */ }
      return;
    }
    window.__telerobotD1B = {
      start() { manager._d1bRecords.length = 0; manager._d1bLastSentRot = { left: null, right: null }; manager._d1bSendAt = null; manager._d3ResetCapture(); manager._d1bEnabled = true; try { manager._d3BeginCapture(); } catch (_) { /* diagnostics cannot affect capture */ } return { enabled: true, capacity: 16384 }; },
      stop() { try { manager._d3EndCapture(); } catch (_) { /* diagnostics cannot affect capture */ } manager._d1bEnabled = false; return manager._d1bRecords.length; },
      count() { return manager._d1bRecords.length; },
      snapshot() { return manager._d1bRecords.map((record) => ({ ...record })); },
      async saveToPc() {
        const records = manager._d1bRecords.slice();
        let d3Section = null;
        try { d3Section = manager._d3BuildSection(); } catch (_) { d3Section = null; }
        const bodyParts = ['{"schema":"teleop_d1b_browser","version":1,"records":['];
        for (let index = 0; index < records.length; index += 1) {
          if (index > 0) bodyParts.push(',');
          bodyParts.push(JSON.stringify(records[index]));
          if ((index + 1) % 128 === 0) {
            await new Promise((resolve) => setTimeout(resolve, 0));
          }
        }
        bodyParts.push('],"d3":');
        try {
          bodyParts.push(JSON.stringify(d3Section || manager._d3BuildSection()));
        } catch (_) {
          bodyParts.push('{"raw":{"count":0,"intervals_ms":[]},"admitted":{"left":{"count":0,"intervals_ms":[]},"right":{"count":0,"intervals_ms":[]}},"same_frame":{"send_count":0,"same_frame_sends":0},"frame_rate":[],"probes":[],"probe_summary":{"n":0,"rtt_min_ms":0,"rtt_median_ms":0,"rtt_p95_ms":0,"offset_median_ms":0,"offset_min_ms":0,"offset_max_ms":0}}');
        }
        bodyParts.push('}');
        const body = new Blob(bodyParts, { type: 'application/json' });
        const response = await fetch('/api/d1b/capture', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body,
          cache: 'no-store'
        });
        let result = {};
        try { result = await response.json(); } catch (_) { /* status fallback below */ }
        if (!response.ok || !result.ok) {
          throw new Error(result.error || `PC save failed (${response.status})`);
        }
        return result;
      },
      download() {
        const blob = new Blob([JSON.stringify({ schema: 'teleop_d1b_browser', version: 1, records: manager._d1bRecords }, null, 2)], { type: 'application/json' });
        const stamp = new Date().toISOString().replace(/[-:]/g, '').replace(/\.\d{3}Z$/, 'Z');
        const link = document.createElement('a'); link.href = URL.createObjectURL(blob); link.download = `teleop_trace_browser_${stamp}.json`; link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        return manager._d1bRecords.length;
      }
    };
  }

  /** Whether D3 input-cadence diagnostics may run (existing D1 flag). */
  _d3DiagnosticsEnabled() {
    try { return !!(window.telerobotConfig && window.telerobotConfig.d1bDiagnosticsEnabled === true); } catch (_) { return false; }
  }

  /** Clear D3 capture state (rings, probes, counters, timers). */
  _d3ResetCapture() {
    try {
      this._d3Admitted = { left: [], right: [] };
      this._d3Probes = [];
      this._d3PendingProbes = {};
      this._d3ProbeCount = 0;
      this._d3SendCount = 0;
      this._d3SameFrameSends = 0;
      this._d3StopProbes();
    } catch (_) { /* diagnostic-only */ }
  }

  /** Enable the raw tick probe and start NTP probes for a new capture. */
  _d3BeginCapture() {
    try {
      if (!this._d3DiagnosticsEnabled()) return;
      try { if (window.__telerobotD3 && typeof window.__telerobotD3.reset === 'function') window.__telerobotD3.reset(); } catch (_) {}
      try { if (window.__telerobotD3 && typeof window.__telerobotD3.enable === 'function') window.__telerobotD3.enable(); } catch (_) {}
      this._d3StartProbes();
    } catch (_) { /* diagnostic-only */ }
  }

  /** Stop NTP probes and freeze the raw tick probe (data kept for save). */
  _d3EndCapture() {
    try { this._d3StopProbes(); } catch (_) {}
    try { if (window.__telerobotD3 && typeof window.__telerobotD3.disable === 'function') window.__telerobotD3.disable(); } catch (_) {}
  }

  /**
   * Record one admitted controller-axes sample per hand: every
   * `updateControllerData` call is one admitted sample (the 16 ms throttle
   * was removed in D3C).
   */
  _d3RecordAdmission(hand) {
    try {
      if (!this._d3DiagnosticsEnabled()) return;
      if (hand !== 'left' && hand !== 'right') return;
      let frameId = null;
      try {
        const current = window.__telerobotD3 && typeof window.__telerobotD3.currentFrameId === 'function'
          ? window.__telerobotD3.currentFrameId() : null;
        frameId = Number.isInteger(current) ? current : null;
      } catch (_) { frameId = null; }
      const ring = this._d3Admitted[hand];
      ring.push({ t_ms: performance.now(), frame_id: frameId });
      if (ring.length > 4096) ring.splice(0, ring.length - 4096);
    } catch (_) { /* diagnostic-only */ }
  }

  /** Schedule the probe burst (8 x ~250 ms) plus the ~3 s upkeep tick. */
  _d3StartProbes() {
    try {
      this._d3StopProbes();
      if (!this._d1bEnabled || !this._d3DiagnosticsEnabled()) return;
      if (typeof setTimeout !== 'function') return;
      for (let index = 0; index < 8; index += 1) {
        this._d3ProbeTimers.push(setTimeout(() => { try { this._d3SendProbe(); } catch (_) {} }, index * 250));
      }
      if (typeof setInterval === 'function') {
        this._d3ProbeTimers.push(setInterval(() => { try { this._d3SendProbe(); } catch (_) {} }, 3000));
      }
    } catch (_) { /* diagnostic-only */ }
  }

  /** Cancel all pending probe timers. */
  _d3StopProbes() {
    try {
      const timers = this._d3ProbeTimers || [];
      for (let index = 0; index < timers.length; index += 1) {
        try { clearTimeout(timers[index]); } catch (_) {}
        try { clearInterval(timers[index]); } catch (_) {}
      }
      this._d3ProbeTimers = [];
    } catch (_) { try { this._d3ProbeTimers = []; } catch (_) {} }
  }

  /**
   * Send one NTP-style clock probe over the existing socket. Bypasses
   * sendControllerData entirely: no sequence, ownership, or rearm touch.
   * @returns {boolean} True when a probe was sent
   */
  _d3SendProbe() {
    try {
      if (!this._d1bEnabled || !this._d3DiagnosticsEnabled()) return false;
      if (this._d3ProbeCount >= 256) return false;
      if (!this.socket || this.socket.readyState !== WebSocket.OPEN) return false;
      const rawId = 'd3-' + Date.now().toString(36) + '-' + this._d3ProbeCount + '-' + Math.floor(Math.random() * 2176782336).toString(36);
      const probeId = String(rawId).slice(0, 64);
      const t1 = performance.now();
      if (!Number.isFinite(t1) || probeId.length < 1) return false;
      this.socket.send(JSON.stringify({ type: 'd3_probe', probe_id: probeId, t1_perf_ms: t1 }));
      try {
        if (!this._d3PendingProbes) this._d3PendingProbes = {};
        this._d3PendingProbes[probeId] = t1;
        const pending = Object.keys(this._d3PendingProbes);
        if (pending.length > 256) delete this._d3PendingProbes[pending[0]];
      } catch (_) { /* pending bookkeeping must never block */ }
      this._d3ProbeCount += 1;
      return true;
    } catch (_) { return false; }
  }

  /** Fold a d3_pong reply into raw samples plus rtt/offset estimates. */
  _d3HandlePong(message) {
    try {
      if (!this._d1bEnabled) return;
      const pending = this._d3PendingProbes || {};
      const probeId = message ? message.probe_id : null;
      if (typeof probeId !== 'string' || !(probeId in pending)) return;
      const t1 = pending[probeId];
      delete pending[probeId];
      const t2 = message.t2_perf_ns;
      const t3 = message.t3_perf_ns;
      const t4 = performance.now();
      if (!Number.isFinite(t1) || !Number.isFinite(t4)) return;
      if (typeof t2 !== 'number' || typeof t3 !== 'number' || !Number.isFinite(t2) || !Number.isFinite(t3)) return;
      const rttMs = (t4 - t1) - (t3 - t2) / 1e6;
      const offsetMs = ((t2 / 1e6 - t1) + (t3 / 1e6 - t4)) / 2;
      if (!Number.isFinite(rttMs) || !Number.isFinite(offsetMs)) return;
      this._d3Probes.push({ probe_id: probeId, t1_ms: t1, t2_ns: t2, t3_ns: t3, t4_ms: t4, rtt_ms: rttMs, offset_ms: offsetMs });
      if (this._d3Probes.length > 256) this._d3Probes.splice(0, this._d3Probes.length - 256);
    } catch (_) { /* diagnostic-only */ }
  }

  /** Median-based probe summary that tolerates n=0 and outliers. */
  _d3ProbeSummary() {
    const empty = { n: 0, rtt_min_ms: 0, rtt_median_ms: 0, rtt_p95_ms: 0, offset_median_ms: 0, offset_min_ms: 0, offset_max_ms: 0 };
    try {
      const probes = this._d3Probes || [];
      const rtts = [];
      const offsets = [];
      for (let index = 0; index < probes.length; index += 1) {
        if (probes[index] && Number.isFinite(probes[index].rtt_ms)) rtts.push(probes[index].rtt_ms);
        if (probes[index] && Number.isFinite(probes[index].offset_ms)) offsets.push(probes[index].offset_ms);
      }
      if (!rtts.length || !offsets.length) return empty;
      rtts.sort((a, b) => a - b);
      offsets.sort((a, b) => a - b);
      const median = (sorted) => {
        const mid = Math.floor(sorted.length / 2);
        return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
      };
      return {
        n: probes.length,
        rtt_min_ms: rtts[0],
        rtt_median_ms: median(rtts),
        rtt_p95_ms: rtts[Math.max(0, Math.ceil(0.95 * rtts.length) - 1)],
        offset_median_ms: median(offsets),
        offset_min_ms: offsets[0],
        offset_max_ms: offsets[offsets.length - 1]
      };
    } catch (_) { return empty; }
  }

  /** Successive finite differences, bounded to `cap` entries. */
  _d3IntervalsMs(times, cap) {
    try {
      const out = [];
      for (let index = 1; index < times.length && out.length < cap; index += 1) {
        const dt = times[index] - times[index - 1];
        if (Number.isFinite(dt)) out.push(dt);
      }
      return out;
    } catch (_) { return []; }
  }

  /** Assemble the optional top-level `d3` capture section. */
  _d3BuildSection() {
    try {
      let rawTimes = [];
      let frameRates = [];
      try {
        const rawSnapshot = window.__telerobotD3 && typeof window.__telerobotD3.snapshot === 'function'
          ? window.__telerobotD3.snapshot() : null;
        if (rawSnapshot && Array.isArray(rawSnapshot.rawTimes)) rawTimes = rawSnapshot.rawTimes.filter(Number.isFinite).slice(-8192);
        if (rawSnapshot && Array.isArray(rawSnapshot.frameRates)) {
          frameRates = rawSnapshot.frameRates
            .filter((entry) => entry && Number.isFinite(entry.t_ms))
            .slice(-512)
            .map((entry) => ({
              t_ms: entry.t_ms,
              frame_rate: (typeof entry.frame_rate === 'number' && Number.isFinite(entry.frame_rate)) ? entry.frame_rate : null
            }));
        }
      } catch (_) { rawTimes = []; frameRates = []; }
      const admitted = {};
      for (const hand of ['left', 'right']) {
        try {
          const ring = (this._d3Admitted && this._d3Admitted[hand]) || [];
          const stamps = [];
          for (let index = 0; index < ring.length; index += 1) {
            if (ring[index] && Number.isFinite(ring[index].t_ms)) stamps.push(ring[index].t_ms);
          }
          admitted[hand] = { count: stamps.length, intervals_ms: this._d3IntervalsMs(stamps, 4096) };
        } catch (_) { admitted[hand] = { count: 0, intervals_ms: [] }; }
      }
      let probes = [];
      try {
        probes = (this._d3Probes || []).slice(-256).map((entry) => ({ ...entry }));
      } catch (_) { probes = []; }
      return {
        raw: { count: rawTimes.length, intervals_ms: this._d3IntervalsMs(rawTimes, 8192) },
        admitted,
        same_frame: { send_count: this._d3SendCount || 0, same_frame_sends: this._d3SameFrameSends || 0 },
        frame_rate: frameRates,
        probes,
        probe_summary: this._d3ProbeSummary()
      };
    } catch (_) {
      return {
        raw: { count: 0, intervals_ms: [] },
        admitted: { left: { count: 0, intervals_ms: [] }, right: { count: 0, intervals_ms: [] } },
        same_frame: { send_count: 0, same_frame_sends: 0 },
        frame_rate: [],
        probes: [],
        probe_summary: { n: 0, rtt_min_ms: 0, rtt_median_ms: 0, rtt_p95_ms: 0, offset_median_ms: 0, offset_min_ms: 0, offset_max_ms: 0 }
      };
    }
  }

  _recordD1bSend(sequence, sentAt) {
    if (!this._d1bEnabled) return;
    const magnitude = (value) => Array.isArray(value) ? Math.sqrt(value.reduce((sum, item) => sum + Number(item || 0) ** 2, 0)) : null;
    const hands = {};
    for (const hand of ['left', 'right']) {
      const data = this.controllerData[hand];
      if (!data) { hands[hand] = null; continue; }
      const rot = Array.isArray(data.rot) ? data.rot.map(Number) : null;
      let rotationDeltaRad = null;
      const prior = this._d1bLastSentRot[hand];
      if (rot && prior && rot.length === 4 && prior.length === 4) {
        const dot = Math.min(1, Math.max(-1, Math.abs(rot.reduce((sum, value, index) => sum + value * prior[index], 0))));
        rotationDeltaRad = 2 * Math.acos(dot);
      }
      if (rot) this._d1bLastSentRot[hand] = rot;
      hands[hand] = {
        sampled_at_performance_ms: this._d1bSampleTimes[hand],
        sample_to_send_ms: Number.isFinite(this._d1bSampleTimes[hand]) ? Math.max(0, sentAt - this._d1bSampleTimes[hand]) : null,
        translation_magnitude: magnitude(data.pos),
        rotation_delta_rad: rotationDeltaRad,
        enabled: !!data.enabled
      };
    }
    const sampleTimes = Object.values(this._d1bSampleTimes).filter(Number.isFinite);
    const latestSample = sampleTimes.length ? Math.max(...sampleTimes) : sentAt;
    // D3 same-frame identification (additive, nullable; existing fields above stay unchanged).
    let d3FrameId = null;
    let d3SameFrame = null;
    try {
      if (this._d3DiagnosticsEnabled()) {
        try {
          const rawFrame = window.__telerobotD3 && typeof window.__telerobotD3.currentFrameId === 'function'
            ? window.__telerobotD3.currentFrameId() : null;
          d3FrameId = Number.isInteger(rawFrame) ? rawFrame : null;
        } catch (_) { d3FrameId = null; }
        try {
          const leftRing = (this._d3Admitted && this._d3Admitted.left) || [];
          const rightRing = (this._d3Admitted && this._d3Admitted.right) || [];
          const latestLeft = leftRing.length ? leftRing[leftRing.length - 1] : null;
          const latestRight = rightRing.length ? rightRing[rightRing.length - 1] : null;
          if (latestLeft && latestRight && Number.isInteger(latestLeft.frame_id) && Number.isInteger(latestRight.frame_id)) {
            d3SameFrame = latestLeft.frame_id === latestRight.frame_id;
          }
        } catch (_) { d3SameFrame = null; }
        this._d3SendCount += 1;
        if (d3SameFrame === true) this._d3SameFrameSends += 1;
      }
    } catch (_) { /* diagnostic-only */ }
    this._d1bRecords.push({
      sequence,
      sample_performance_ms: latestSample,
      send_performance_ms: sentAt,
      sample_to_send_ms: Math.max(0, sentAt - latestSample),
      send_interval_ms: this._d1bSendAt === null ? null : sentAt - this._d1bSendAt,
      natural_wrist_arc: this.runtimeSettings?.natural_wrist_arc === 'On',
      d3_frame_id: d3FrameId,
      d3_same_frame: d3SameFrame,
      hands
    });
    this._d1bSendAt = sentAt;
    if (this._d1bRecords.length > 16384) this._d1bRecords.splice(0, this._d1bRecords.length - 16384);
  }

  /**
   * Send current controller data to the server (FramePacket + monotonic seq)
   */
  sendControllerData() {
    // D3C: any explicit send subsumes/cancels a pending coalesced frame,
    // even when a gate below suppresses the packet.
    this._pendingFrameSend = null;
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
      const sequence = this.controllerSequence;
      this.socket.send(JSON.stringify(payload));
      this.controllerSequence += 1;
      if (this._d1bEnabled) {
        try { this._recordD1bSend(sequence, performance.now()); } catch (_) { /* diagnostics cannot affect packet progression */ }
      }
    } catch (error) {
      console.error('❌ Failed to send controller data:', error);
    }
  }

  setMappingEditorActive(active) {
    // Suspend/resume robot teleoperation for the Custom Controller Mapping
    // sub-page. The suspension is page-local (neutralize + the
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
      this._cancelPendingCoalescedSend();
      this.clearPendingAction();
      this.neutralizeControllerData();
    } else {
      this.clearPendingAction();
    }
    return true;
  }
  /**
   * Send live runtime control settings to the backend.
   * @param {string} workspaceScale - "1:1 (Normal)" or "2:1 (Delicate)"
   * @param {string} gripperTriggerMode - "Press Trigger to Close" or "Press Trigger to Open"
   */
  sendRuntimeSettings(workspaceScale, gripperTriggerMode, motionSmoothing = 'Balanced', gripperSpeedMode = undefined, clamps = {}, naturalWristArc = 'Off', controlScheme = undefined, controlBindings = undefined, wristRollSpeedMode = undefined) {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      console.warn('⚠️ Cannot send runtime settings: WebSocket not connected');
      return false;
    }

    const arc = naturalWristArc === 'On' ? 'On' : 'Off';
    const payload = {
      type: 'runtime_settings',
      workspace_scale: workspaceScale,
      gripper_trigger_mode: gripperTriggerMode,
      motion_smoothing: motionSmoothing,
      natural_wrist_arc: arc
    };
    // E1.3: speed keys ride the same partial-packet rule as the
    // controller-mapping fields — included only when defined so a
    // pre-hydration send can never clobber persisted speeds with defaults.
    // The backend preserves omitted speed fields.
    if (gripperSpeedMode !== undefined) {
      payload.gripper_speed_mode = gripperSpeedMode;
    }
    if (wristRollSpeedMode !== undefined) {
      payload.wrist_roll_speed_mode = wristRollSpeedMode;
    }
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
   * Request one Diagnostic Capture transition on the existing backend
   * recorder. Narrow relay: {type:'teleop_capture', enabled:bool}. The
   * backend validates (bool + owner + Debug/diagnostics gating) and
   * atomically writes the EXISTING .quest_motion_capture_command.json; the
   * existing CLI poller starts/stops the single QuestMotionCapture.
   * Debug Mode never auto-starts capture; capture defaults OFF.
   */
  sendTeleopCapture(enabled) {
    if (!this.isConnected || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      console.warn('⚠️ Cannot send capture request: WebSocket not connected');
      return false;
    }
    try {
      this.socket.send(JSON.stringify({ type: 'teleop_capture', enabled: enabled === true }));
      return true;
    } catch (error) {
      console.error('❌ Failed to send capture request:', error);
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
