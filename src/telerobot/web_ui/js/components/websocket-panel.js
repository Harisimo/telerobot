/**
 * Teleoperation settings panel.
 *
 * The transport remains an implementation detail: one compact panel contains
 * Control, General, and Recording tabs so the same controls work in immersive
 * and desktop browser modes without competing side panels.
 */
AFRAME.registerComponent('websocket-panel', {
  schema: {
    width: { type: 'number', default: 0.86 },
    // The panel height is fitted to the active tab by _layoutContent.  Keep a
    // compact fallback here for the first A-Frame component update.
    height: { type: 'number', default: 0.92 },
    position: { type: 'vec3', default: { x: -1.35, y: 1.5, z: -1.5 } }
  },

  init: function() {
    this.isResetting = false; // Prevent multiple reset triggers

    // Panels start locked so users cannot accidentally move them
    // while operating the gripper.
    if (window.panelsLocked === undefined) {
      window.panelsLocked = true;
    }
    if (!window._panelElements) {
      window._panelElements = [];
    }

    // Runtime control settings shown in VR.
    this.workspaceScale = '1:1 (Normal)';
    this.gripperTriggerMode = 'Press Trigger to Open';
    this.motionSmoothing = 'Balanced';
    this.motionSmoothingPresets = ['Off', 'Light', 'Balanced', 'Smooth', 'Very Smooth'];
    this.gripperSpeedMode = 'Normal';
    this.jointClampMode = 'High';
    this.endEffectorClampMode = 'High';
    this.jointClampModes = ['Off', 'Low', 'Medium', 'High', 'Custom'];
    this.endEffectorClampModes = ['Off', 'Low', 'Medium', 'High', 'Custom'];
    this.jointCustomDeg = 10;
    this.endEffectorCustomMm = 100;
    this.clampSettingsDirty = false;
    this.runtimeSettingsRevision = -1;
    // In-scene numeric keypad for Custom clamp entry. The keypad modal is
    // created once in createPanel and reused; typing into it never sends
    // settings and never mutates the stored custom values.
    this.keypadOpen = false;
    this.keypadField = null;
    this.keypadText = '';

    // Recording state and lifecycle are intentionally owned by this one
    // component now that the former dataset panel is folded into Recording.
    // The state shape and action flow mirror dataset-panel exactly so backend
    // contracts and authoritative transitions remain unchanged.
    this.isCountingDown = false;
    this.countdownTimer = null;
    this.pendingTimer = null;
    this.pendingLabel = '';
    this.pendingExpected = null;
    this.pendingAudioCue = null;
    this.notice = '';
    this.discardConfirmationTimer = null;
    this.discardConfirmation = false;
    this.backendState = {
      configured: !!(window.telerobotConfig && window.telerobotConfig.datasetConfigured),
      recording: false,
      finalized: false,
      auto_return: true
    };
    
    // Bind methods
    this.onConnectButtonAction = this.onConnectButtonAction.bind(this);
    this.onConnectButtonPress = this.onConnectButtonPress.bind(this);
    this.onScaleButtonAction = this.onScaleButtonAction.bind(this);
    this.onTriggerModeButtonAction = this.onTriggerModeButtonAction.bind(this);
    this.onSmoothingButtonAction = this.onSmoothingButtonAction.bind(this);
    this.onGripSpeedButtonAction = this.onGripSpeedButtonAction.bind(this);
    this.onJointClampButtonAction = this.onJointClampButtonAction.bind(this);
    this.onEndEffectorClampButtonAction = this.onEndEffectorClampButtonAction.bind(this);
    this.onJointCustomButtonAction = this.onJointCustomButtonAction.bind(this);
    this.onEndEffectorCustomButtonAction = this.onEndEffectorCustomButtonAction.bind(this);
    this.onKeypadApply = this.onKeypadApply.bind(this);
    this.onKeypadCancel = this.onKeypadCancel.bind(this);
    this.onResetButtonAction = this.onResetButtonAction.bind(this);
    this.onLockButtonAction = this.onLockButtonAction.bind(this);
    this.onCameraVisibilityToggle = this.onCameraVisibilityToggle.bind(this);
    this.onTerminalVisibilityToggle = this.onTerminalVisibilityToggle.bind(this);
    this.onCameraRefresh = this.onCameraRefresh.bind(this);
    this.onConnectionChange = this.onConnectionChange.bind(this);
    this.onRuntimeSettingsState = this.onRuntimeSettingsState.bind(this);
    this.onRuntimeSettingsAck = this.onRuntimeSettingsAck.bind(this);
    this.onPanelGrabEnd = this.onPanelGrabEnd.bind(this);
    this.onControlTabAction = this.onControlTabAction.bind(this);
    this.onGeneralTabAction = this.onGeneralTabAction.bind(this);
    this.onRecordingTabAction = this.onRecordingTabAction.bind(this);
    this.onRecordAction = this.onRecordAction.bind(this);
    this.onDiscardAction = this.onDiscardAction.bind(this);
    this.onFinalizeAction = this.onFinalizeAction.bind(this);
    this.onDatasetState = this.onDatasetState.bind(this);
    this.onExternalStopRequested = this.onExternalStopRequested.bind(this);
    this.onArUnsupported = this.onArUnsupported.bind(this);
    this.cameraVisible = this.loadVisibility('telerobot.cameraPanelVisible');
    this.terminalVisible = this.loadVisibility('telerobot.terminalPanelVisible');
    
    this.createPanel();
    
    // Register panel and retroactively apply the lock in case other
    // panels were created before this init (race condition).
    window._panelElements.push(this.panel);
    setTimeout(() => this._setAllPanelsLocked(window.panelsLocked), 0);

    // Subscribe to connection state changes
    if (window.webSocketManager) {
      window.webSocketManager.addConnectionChangeListener(this.onConnectionChange);
      if (typeof window.webSocketManager.addDatasetStateListener === 'function') {
        window.webSocketManager.addDatasetStateListener(this.onDatasetState);
      }
      // Initial sync: without this the panel renders its static
      // 'Disconnected' default forever when it subscribes after the
      // transport already opened (e.g. panel re-init while connected).
      this.onConnectionChange(window.webSocketManager.connectionStatus);
    }
    window.addEventListener('telerobot-runtime-settings', this.onRuntimeSettingsState);
    window.addEventListener('telerobot-runtime-settings-ack', this.onRuntimeSettingsAck);
    window.addEventListener('telerobot-ar-unsupported', this.onArUnsupported);
    window.addEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    this.refreshRecordingUi();
  },

  onArUnsupported: function() {
    if (this.statusText) this.statusText.setAttribute('value', 'AR unavailable; teleop blocked');
  },

  onRuntimeSettingsState: function(event) {
    const settings = event?.detail || {};
    const revision = Number(settings.revision);
    if (Number.isFinite(revision)) {
      if (revision < this.runtimeSettingsRevision) return;
      this.runtimeSettingsRevision = revision;
    }
    if (typeof settings.workspace_scale === 'string') this.workspaceScale = settings.workspace_scale;
    if (typeof settings.gripper_trigger_mode === 'string') this.gripperTriggerMode = settings.gripper_trigger_mode;
    if (typeof settings.motion_smoothing === 'string') this.motionSmoothing = settings.motion_smoothing;
    if (typeof settings.gripper_speed_mode === 'string') this.gripperSpeedMode = settings.gripper_speed_mode;
    if (typeof settings.joint_movement_clamp === 'string') this.jointClampMode = settings.joint_movement_clamp;
    if (Number.isFinite(Number(settings.joint_movement_clamp_custom_deg))) this.jointCustomDeg = Number(settings.joint_movement_clamp_custom_deg);
    if (typeof settings.end_effector_movement_clamp === 'string') this.endEffectorClampMode = settings.end_effector_movement_clamp;
    if (Number.isFinite(Number(settings.end_effector_movement_clamp_custom_cm))) this.endEffectorCustomMm = Number(settings.end_effector_movement_clamp_custom_cm) * 10;
    this.updateControlControls();
  },

  onRuntimeSettingsAck: function(event) {
    const ack = event?.detail || {};
    const revision = Number(ack.revision);
    if (Number.isFinite(revision) && revision < this.runtimeSettingsRevision) return;
    // Rejections also carry the authoritative all-eight-field state. Apply it
    // before displaying the error so a failed request cannot leave controls
    // visually advertising an unapplied value.
    this.onRuntimeSettingsState(event);
    if (ack.accepted) {
      // The backend echoes the authoritative durable clamps, which may differ
      // after an owner handoff or live validation failure. Keep the compact
      // panel aligned with the applied state rather than the requested one.
      // Keep the useful connection status visible; successful acknowledgements
      // are intentionally not rendered as an internal generation counter.
    } else {
      // Rejected acknowledgements still carry the authoritative applied
      // values. Restore them immediately instead of leaving the rejected
      // optimistic selection visible in the headset.
      this.onRuntimeSettingsState(event);
      // Transient display only: settings acks must not overwrite the
      // connection state. The live label is restored on a short timer.
      if (this.statusText) this.statusText.setAttribute('value', 'Runtime settings rejected');
      if (this._statusRestoreTimer) clearTimeout(this._statusRestoreTimer);
      this._statusRestoreTimer = setTimeout(() => {
        this._statusRestoreTimer = null;
        const current = (window.webSocketManager && window.webSocketManager.connectionStatus)
          || 'disconnected';
        this.onConnectionChange(current);
      }, 2500);
    }
  },

  createPanel: function() {
    const { width, height, position } = this.data;
    // All content uses these fixed local coordinates inside the content
    // wrapper so changing tabs refits the root box around the fixed top
    // edge without moving the header in the world.
    this.layout = {
      top: 0.40,
      statusY: 0.28,
      tabsY: 0.17,
      firstRowY: 0.055,
      rowStep: 0.080,
      buttonHeight: 0.066,
      bottomPadding: 0.075,
      tabWidth: width * 0.30,
      tabTextWidth: width * 0.29,
      buttonWidth: width * 0.78,
      statusTextWidth: width * 0.72,
      textWidth: width * 0.92
    };
    this.panel = document.createElement('a-box');
    this.panel.setAttribute('class', 'draggable');
    this.panel.setAttribute('position', `${position.x} ${position.y} ${position.z}`);
    this.panel.setAttribute('width', width);
    this.panel.setAttribute('height', height);
    this.panel.setAttribute('depth', '0.02');
    this.panel.setAttribute('color', '#1a1a2e');
    this.panel.setAttribute('opacity', '0.94');
    this.panel.setAttribute('grabbable', window.panelsLocked
      ? 'startButtons: none; endButtons: none'
      : 'startButtons: triggerdown; endButtons: triggerup');
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', 'smoothing: 0.05');
    // Top-edge anchor: the ROOT a-box is the meshed grab/drag target and
    // carries the fitted height. SHARED_MIN 0.84 is the common footprint;
    // topAnchor pins the top edge in the world (default 1.5 + 0.42 = 1.92)
    // so compact fits land exactly on '-1.35 1.5 -1.5' and growth extends
    // purely downward. Panel pose is component-owned state: _panelX/_panelZ
    // and topAnchor are initialized here from the schema and NEVER derived
    // from live DOM reads (real A-Frame returns the object3D alias, which
    // is (0,0,0) pre-attach — the cause of the on-device floor spawn). A
    // user-moved (grabbed) panel re-pins via the grab-end listener below.
    this._panelX = position.x;
    this._panelZ = position.z;
    this.topAnchor = position.y + 0.84 / 2;
    this.currentHeight = null;
    // ONE content wrapper glues every content child to the fixed top edge.
    // On every fit its y = h/2 - 0.42 (0 at compact 0.84), so title world y
    // = topAnchor - 0.065 and content top = topAnchor - 0.02 stay constant.
    this.contentWrapper = document.createElement('a-entity');
    this.panel.appendChild(this.contentWrapper);

    const text = (value, x, y, options = {}) => {
      const item = document.createElement('a-text');
      item.setAttribute('value', value);
      item.setAttribute('align', options.align || 'center');
      item.setAttribute('position', `${x} ${y} 0.015`);
      item.setAttribute('width', options.width || this.layout.textWidth);
      item.setAttribute('color', options.color || '#ffffff');
      this.contentWrapper.appendChild(item);
      return item;
    };
    // Keep the panel identity task-oriented; transport details live in the
    // compact connection status row below it.
    text('Teleoperation', 0, this.layout.top - 0.045, { width: width * 0.98 });

    this.statusIndicator = document.createElement('a-circle');
    this.statusIndicator.setAttribute('radius', '0.018');
    this.statusIndicator.setAttribute('position', `${-width * 0.33} ${this.layout.statusY} 0.015`);
    this.statusIndicator.setAttribute('color', '#ff4444');
    this.contentWrapper.appendChild(this.statusIndicator);
    this.statusText = document.createElement('a-text');
    this.statusText.setAttribute('value', 'Disconnected');
    this.statusText.setAttribute('align', 'left');
    this.statusText.setAttribute('position', `${-width * 0.27} ${this.layout.statusY} 0.015`);
    // This label is left-aligned beside the indicator; keep its right edge
    // inside the panel instead of using the centered content width.
    this.statusText.setAttribute('width', this.layout.statusTextWidth);
    this.statusText.setAttribute('color', '#cccccc');
    this.contentWrapper.appendChild(this.statusText);

    // Three adjacent tab hit surfaces are narrower than the content buttons;
    // their fixed gaps prevent visual or raycast overlap at every panel width.
    // Tab labels are short but render through the same vr-button path.
    // A-Frame 1.5.0 sizes an a-text glyph cell as W/(K+0.5) and the label
    // block as N*W/(K+0.5): tabs use wrap-count 9 (char 0.2494/9.5 = 0.0262 m;
    // 'Recording' 9 chars -> block 9*0.2494/9.5 = 0.2363 <= 0.2494 text width).
    // The wrap travels in the creation data so it is set synchronously with
    // the text entity (see vr-button textWrapCount).
    this.tabControlButton = this._makeButton('Control', -width * 0.33, this.layout.tabsY, this.onControlTabAction, '#3949AB', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
    this.tabGeneralButton = this._makeButton('General', 0, this.layout.tabsY, this.onGeneralTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
    this.tabRecordingButton = this._makeButton('Recording', width * 0.33, this.layout.tabsY, this.onRecordingTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
    this.contentWrapper.appendChild(this.tabControlButton);
    this.contentWrapper.appendChild(this.tabGeneralButton);
    this.contentWrapper.appendChild(this.tabRecordingButton);

    this.controlGroup = document.createElement('a-entity');
    this.generalGroup = document.createElement('a-entity');
    this.recordingGroup = document.createElement('a-entity');
    this.contentWrapper.appendChild(this.controlGroup);
    this.contentWrapper.appendChild(this.generalGroup);
    this.contentWrapper.appendChild(this.recordingGroup);

    const controlButton = (textValue, y, callback, color = '#455A64') => {
      const button = this._makeButton(textValue, 0, y, callback, color, false, this.layout.buttonWidth);
      this.controlGroup.appendChild(button);
      return button;
    };
    this.scaleButton = controlButton('Workspace Scale: 1:1', 0, this.onScaleButtonAction, '#3F51B5');
    this.triggerModeButton = controlButton('Trigger: Open', 0, this.onTriggerModeButtonAction, '#E91E63');
    this.smoothingButton = controlButton('Smooth: Balanced', 0, this.onSmoothingButtonAction, '#2196F3');
    this.gripSpeedButton = controlButton('Grip Speed: Normal', 0, this.onGripSpeedButtonAction, '#009688');
    this.jointClampButton = controlButton('Joint: High', 0, this.onJointClampButtonAction);
    this.endEffectorClampButton = controlButton('EE: High', 0, this.onEndEffectorClampButtonAction);
    this.jointCustomButton = controlButton('Joint Custom: 10 degrees', 0, this.onJointCustomButtonAction, '#607D8B');
    this.endEffectorCustomButton = controlButton('EE Custom: 100 mm', 0, this.onEndEffectorCustomButtonAction, '#607D8B');
    // ONE shared per-tick reference block (three lines). It is shown while
    // ANY Custom row is visible on the Control tab and hidden otherwise,
    // so joint-only, EE-only, and both-Custom share the same seat.
    const helpText = (value) => {
      const item = document.createElement('a-text');
      item.setAttribute('value', value);
      item.setAttribute('align', 'center');
      item.setAttribute('position', `0 0 0.015`);
      item.setAttribute('width', this.layout.textWidth);
      // Typography: text width is 0.7912 (panel width 0.86 * 0.92) and an
      // a-text glyph cell is width/wrapCount. The longest line
      // ('Joints: deg/tick · EE: mm/tick', 30 chars) fits its block on
      // ONE line with margin: 30/38 * 0.7912 ~= 0.625 <= 0.7912. All lines
      // share the same cell (0.7912/38 ~= 0.0208 per char, 0.7912/38.5 ~=
      // 0.0206 rendered), so nothing wraps or clips the '°'/'mm'.
      item.setAttribute('wrap-count', '38');
      item.setAttribute('color', '#b0bec5');
      item.setAttribute('visible', false);
      this.controlGroup.appendChild(item);
      return item;
    };
    // Shared block: rate header, per-tick units, preset values. All required
    // content and 30 Hz semantics are preserved in three lines (21/30/27
    // chars, each <= 38 and each block <= 0.7912).
    this.customHelpLine1 = helpText('Custom values @ 30 Hz');
    this.customHelpLine2 = helpText('Joints: deg/tick · EE: mm/tick');
    this.customHelpLine3 = helpText('Low 5 · Medium 10 · High 20');

    const generalButton = (textValue, y, callback, color = '#455A64', disabled = false) => {
      const button = this._makeButton(textValue, 0, y, callback, color, disabled, this.layout.buttonWidth);
      this.generalGroup.appendChild(button);
      return button;
    };
    this.connectButton = generalButton('Connect', 0.19, this.onConnectButtonAction, '#4CAF50');
    this.connectButton.addEventListener('button-press', this.onConnectButtonPress);
    this.cameraVisibilityButton = generalButton(
      this.cameraVisible ? 'Hide Cameras' : 'Show Cameras', 0.08,
      this.onCameraVisibilityToggle
    );
    this.terminalVisibilityButton = generalButton(
      this.terminalVisible ? 'Hide Log' : 'Show Log', -0.03,
      this.onTerminalVisibilityToggle
    );
    this.cameraRefreshButton = generalButton('Refresh Cameras', -0.14, this.onCameraRefresh);
    this.lockButton = generalButton('Panels: Locked', -0.25, this.onLockButtonAction, '#795548');
    this.resetButton = generalButton('Reset: Hold Right Stick', -0.36, this.onResetButtonAction, '#FF9800', true);
    this.recordingStatusText = text('not recording', 0, 0.11, {
      width: width * 0.92, color: '#FFD54F'
    });
    this.recordingGroup.appendChild(this.recordingStatusText);
    this.autoReturnText = text('Auto-return: On', 0, -0.23, {
      width: width * 0.92, color: '#b0bec5'
    });
    this.recordingGroup.appendChild(this.autoReturnText);
    const recordingButton = (textValue, y, callback, color) => {
      const button = this._makeButton(textValue, 0, y, callback, color, true, this.layout.buttonWidth);
      this.recordingGroup.appendChild(button);
      return button;
    };
    this.recordButton = recordingButton('Start Recording', 0.025, this.onRecordAction, '#4CAF50');
    this.discardButton = recordingButton('Discard Episode', -0.067, this.onDiscardAction, '#FB8C00');
    this.finalizeButton = recordingButton('Finalize Dataset', -0.159, this.onFinalizeAction, '#2196F3');
    this.controlRows = [
      this.scaleButton, this.triggerModeButton, this.smoothingButton,
      this.gripSpeedButton, this.jointClampButton, this.endEffectorClampButton,
      this.jointCustomButton, this.endEffectorCustomButton
    ];
    this.generalRows = [
      this.connectButton, this.cameraVisibilityButton, this.terminalVisibilityButton,
      this.cameraRefreshButton, this.lockButton, this.resetButton
    ];
    this.recordingRows = [this.recordButton, this.discardButton, this.finalizeButton];
    // In-scene numeric keypad modal for Custom clamp entry. There is no
    // native Quest keyboard or DOM input in this UI, so Custom values are
    // typed here. The modal is created ONCE and reused; its button-action
    // listeners are attached once below so open/close cycles cannot
    // accumulate handlers.
    this.keypadGroup = document.createElement('a-entity');
    this.keypadGroup.setAttribute('visible', false);
    this.contentWrapper.appendChild(this.keypadGroup);
    const keypadText = (value, y, color = '#ffffff') => {
      const item = document.createElement('a-text');
      item.setAttribute('value', value);
      item.setAttribute('align', 'center');
      item.setAttribute('position', `0 ${y} 0.015`);
      item.setAttribute('width', this.layout.textWidth);
      item.setAttribute('color', color);
      this.keypadGroup.appendChild(item);
      return item;
    };
    this.keypadTitleText = keypadText('', 0.10);
    this.keypadDisplayText = keypadText('', 0.03);
    this.keypadErrorText = keypadText('', -0.45, '#EF9A9A');
    this.keypadButtons = [];
    this.keypadButtonByLabel = {};
    const keypadKey = (label, x, y, callback, color = '#455A64') => {
      // Same W/(K+0.5) sizing: digit keys wrap-count 3 (glyph cell
      // 0.11696/3.5 = 0.0334 m, ~17.5% below the prior 0.1419/3.5 = 0.0405 m
      // and ~32% below the legacy 0.172/3.5 = 0.0491 m); word keys
      // (Back/Clear/Apply/Cancel) wrap-count 6 ('Cancel' 6 chars ->
      // 6*0.172/6.5 = 0.1588 <= 0.172 text width).
      const wordKey = label === 'Back' || label === 'Clear' || label === 'Apply' || label === 'Cancel';
      const button = this._makeButton(label, x, y, callback, color, false, width * 0.22, wordKey ? width * 0.20 : width * 0.136, wordKey ? 6 : 3);
      this.keypadGroup.appendChild(button);
      this.keypadButtons.push(button);
      this.keypadButtonByLabel[label] = button;
      return button;
    };
    const keyX = (col) => (col - 1) * width * 0.27;
    const keyY = (row) => -0.05 - row * this.layout.rowStep;
    [['1', '2', '3'], ['4', '5', '6'], ['7', '8', '9'], ['.', '0', 'Back']].forEach((rowLabels, row) => {
      rowLabels.forEach((label, col) => {
        keypadKey(label, keyX(col), keyY(row), () => this._onKeypadInput(label));
      });
    });
    keypadKey('Clear', keyX(0), keyY(4), () => this._onKeypadInput('Clear'));
    keypadKey('Apply', keyX(1), keyY(4), this.onKeypadApply, '#4CAF50');
    keypadKey('Cancel', keyX(2), keyY(4), this.onKeypadCancel, '#f44336');
    this.activeTab = 'general';
    this.updateControlControls();
    this._setActiveTab('general');
    // The ONLY live position read: post-attach, post-user-move grab-end
    // re-pins the component-owned pose (see onPanelGrabEnd). Fits never read.
    this.panel.addEventListener('grab-end', this.onPanelGrabEnd);
    this.el.appendChild(this.panel);
  },

  onPanelGrabEnd: function() {
    if (!this.panel) return;
    const live = this.panel.getAttribute('position');
    let x = null;
    let y = null;
    let z = null;
    if (typeof live === 'string') {
      const parts = live.split(' ');
      if (parts.length === 3) {
        x = Number(parts[0]);
        y = Number(parts[1]);
        z = Number(parts[2]);
      }
    } else if (live && typeof live.x === 'number' && typeof live.y === 'number' && typeof live.z === 'number') {
      x = live.x;
      y = live.y;
      z = live.z;
    }
    if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) return;
    this._panelX = x;
    this._panelZ = z;
    this.topAnchor = y + (this.currentHeight || 0.84) / 2;
  },

  _makeButton: function(textValue, x, y, callback, color = '#455A64', disabled = false, buttonWidth = null, textWidth = null, textWrapCount = 0) {
    const button = document.createElement('a-entity');
    const { width, height } = this.data;
    button.setAttribute('vr-button', {
      width: buttonWidth || width * 0.78, height: this.layout?.buttonHeight || height * 0.072, color,
      hoverColor: '#607D8B', pressedColor: '#263238', text: textValue,
      textWidth: textWidth || this.layout?.textWidth || width * 1.08,
      // Row buttons pass 0 and keep the A-Frame default wrapping; tabs and
      // keypad keys pass an explicit wrap-count (see call sites for the
      // W/(K+0.5) sizing). Set synchronously at creation by vr-button, so no
      // post-hoc lookup can race A-Frame init and silently no-op.
      textWrapCount, disabled
    });
    button.setAttribute('position', `${x} ${y} 0.015`);
    if (callback) {
      // Ignore an action that was already queued while a tab switched. The
      // raycaster class is the authoritative interactive-state bit; this
      // guard makes the same invariant hold for synthetic/stale events too.
      const actionHandler = (event) => {
        if (button.classList && !button.classList.contains('clickable')) return;
        callback(event);
      };
      button._websocketPanelActionHandler = actionHandler;
      button.addEventListener('button-action', actionHandler);
    }
    return button;
  },

  _setActiveTab: function(tab) {
    this.activeTab = ['control', 'general', 'recording'].includes(tab) ? tab : 'general';
    this.controlGroup?.setAttribute('visible', this.activeTab === 'control');
    this.generalGroup?.setAttribute('visible', this.activeTab === 'general');
    this.recordingGroup?.setAttribute('visible', this.activeTab === 'recording');
    this._layoutContent();
    this._syncInteractiveTargets();
    this.tabControlButton?.components['vr-button']?.setColor(
      this.activeTab === 'control' ? '#3949AB' : '#263238'
    );
    this.tabGeneralButton?.components['vr-button']?.setColor(
      this.activeTab === 'general' ? '#3949AB' : '#263238'
    );
    this.tabRecordingButton?.components['vr-button']?.setColor(
      this.activeTab === 'recording' ? '#3949AB' : '#263238'
    );
  },

  onControlTabAction: function() { this._setActiveTab('control'); },
  onGeneralTabAction: function() { this._setActiveTab('general'); },
  onRecordingTabAction: function() { this._setActiveTab('recording'); },

  // ONE shared fit for every layout state (normal tabs + keypad modal).
  // SHARED_MIN = 0.84 is the common footprint of Control compact, General,
  // and Recording; Custom/help content expands below that baseline while the
  // keypad modal keeps its own larger fit. The ROOT a-box carries the fitted
  // height and its top edge is pinned at topAnchor: position.y + h/2 ===
  // topAnchor on every fit, so the header/title/status/tabs keep a constant
  // world y at every height and compact restore returns exactly to
  // '-1.35 1.5 -1.5'. The wrapper y = h/2 - 0.42 glues content to that edge.
  // Panel pose is component-owned state (_panelX/_panelZ/topAnchor): this fit
  // makes ZERO getAttribute('position') reads. Real A-Frame returns the
  // object3D alias there, which is (0,0,0) pre-attach — the cause of the
  // on-device floor spawn. Non-finite state falls back to schema values.
  _fitPanelToContent: function(bottom) {
    const panelHeight = Math.max(0.84, this.layout.top - bottom);
    let fitX = this._panelX;
    let fitZ = this._panelZ;
    let fitTop = this.topAnchor;
    if (!Number.isFinite(fitX)) fitX = this.data.position.x;
    if (!Number.isFinite(fitZ)) fitZ = this.data.position.z;
    if (!Number.isFinite(fitTop)) fitTop = this.data.position.y + 0.84 / 2;
    this.panel.setAttribute('height', panelHeight);
    this.panel.setAttribute('position', `${fitX} ${fitTop - panelHeight / 2} ${fitZ}`);
    if (this.contentWrapper) {
      this.contentWrapper.setAttribute('position', `0 ${panelHeight / 2 - 0.42} 0`);
    }
    this.currentHeight = panelHeight;
    return panelHeight;
  },

  _layoutContent: function() {
    if (!this.layout || !this.panel) return;
    if (this.keypadOpen && this.keypadGroup) {
      // The keypad modal replaces every tab's content without reserving
      // space for the hidden Custom rows underneath. The active tab is left
      // untouched so closing restores the exact previous geometry.
      this.controlGroup?.setAttribute('visible', false);
      this.generalGroup?.setAttribute('visible', false);
      this.recordingGroup?.setAttribute('visible', false);
      this.customHelpLine1?.setAttribute('visible', false);
      this.customHelpLine2?.setAttribute('visible', false);
      this.customHelpLine3?.setAttribute('visible', false);
      this.keypadGroup.setAttribute('visible', true);
      if (this.keypadTitleText) this.keypadTitleText.setAttribute('position', '0 0.10 0.015');
      if (this.keypadDisplayText) this.keypadDisplayText.setAttribute('position', '0 0.03 0.015');
      const keyRows = Math.max(1, Math.ceil((this.keypadButtons || []).length / 3));
      (this.keypadButtons || []).forEach((button, index) => {
        const row = Math.floor(index / 3);
        const col = index % 3;
        button.setAttribute('position', `${(col - 1) * this.data.width * 0.27} ${-0.05 - row * this.layout.rowStep} 0.015`);
      });
      if (this.keypadErrorText) {
        this.keypadErrorText.setAttribute('position', `0 ${-0.05 - (keyRows - 1) * this.layout.rowStep - 0.08} 0.015`);
      }
      const bottom = -0.05 - (keyRows - 1) * this.layout.rowStep - 0.08 - this.layout.bottomPadding;
      // Same top-edge-anchored fit as the tab paths: the root top edge
      // stays at topAnchor and the keypad grows downward without clipping.
      this._fitPanelToContent(bottom);
      return;
    }
    this.keypadGroup?.setAttribute('visible', false);
    // Restore tab-group visibility without switching tabs (keypad close path).
    if (['control', 'general', 'recording'].includes(this.activeTab)) {
      this.controlGroup?.setAttribute('visible', this.activeTab === 'control');
      this.generalGroup?.setAttribute('visible', this.activeTab === 'general');
      this.recordingGroup?.setAttribute('visible', this.activeTab === 'recording');
    }
    const controlVisible = [
      this.scaleButton, this.triggerModeButton, this.smoothingButton,
      this.gripSpeedButton, this.jointClampButton, this.endEffectorClampButton,
      this.jointClampMode === 'Custom' ? this.jointCustomButton : null,
      this.endEffectorClampMode === 'Custom' ? this.endEffectorCustomButton : null
    ].filter(Boolean);
    const rows = this.activeTab === 'general' ? this.generalRows
      : (this.activeTab === 'recording' ? this.recordingRows : controlVisible);
    // Recording keeps a little more breathing room for its status line while
    // retaining the same compact fitted height calculation.
    const rowOrigin = this.activeTab === 'recording'
      ? this.layout.firstRowY - 0.020
      : this.layout.firstRowY;
    rows.forEach((button, index) => {
      button.setAttribute('position', `0 ${rowOrigin - index * this.layout.rowStep} 0.015`);
    });
    const lastY = this.layout.firstRowY - Math.max(rows.length - 1, 0) * this.layout.rowStep;
    let bottom = lastY - this.layout.bottomPadding;
    // ONE shared per-tick reference block seated after the last Control
    // row. It takes no space when no Custom row is shown, and the Custom
    // buttons themselves keep their exact packed positions. The seat is the
    // same whether one or both Custom rows show (no per-source stacking):
    // each line steps a uniform 0.040 below the lastY - 0.055 seat.
    const showCustomHelp = this.activeTab === 'control'
      && (this.jointClampMode === 'Custom' || this.endEffectorClampMode === 'Custom');
    this.customHelpLine1?.setAttribute('visible', showCustomHelp);
    this.customHelpLine2?.setAttribute('visible', showCustomHelp);
    this.customHelpLine3?.setAttribute('visible', showCustomHelp);
    if (showCustomHelp) {
      let helpY = lastY - 0.055;
      for (const line of [this.customHelpLine1, this.customHelpLine2, this.customHelpLine3]) {
        line.setAttribute('position', `0 ${helpY} 0.015`);
        helpY -= 0.040;
      }
      bottom = helpY;
    }
    // Top-edge-anchored shared fit: the root top edge stays at topAnchor
    // and the bottom edge extends downward, so compact tabs share the 0.84
    // footprint.
    const panelHeight = this._fitPanelToContent(bottom);
    // Keep the Recording status in the gap between the tab strip and first
    // action row (tabs bottom at 0.137, first button top at 0.068).
    if (this.recordingStatusText) this.recordingStatusText.setAttribute('position', `0 ${this.layout.firstRowY + 0.050} 0.015`);
    if (this.autoReturnText) this.autoReturnText.setAttribute('position', `0 ${lastY - 0.105} 0.015`);
  },

  _setButtonInteractive: function(button, active) {
    if (!button || !button.classList) return;
    const component = button.components && button.components['vr-button'];
    if (!active && component && (component.isHovered || component.isPressed || component.uiInteractionActive)) {
      // Removing a target from the selector does not necessarily produce an
      // intersection-cleared event in every A-Frame release. Clean the
      // component state explicitly before dropping its raycast class.
      if (typeof component.onMouseLeave === 'function') component.onMouseLeave();
    }
    if (active) button.classList.add('clickable');
    else button.classList.remove('clickable');
  },

  _syncInteractiveTargets: function() {
    if (this.keypadOpen) {
      // Modal exclusivity: every panel button outside the modal loses its
      // raycast class (with the existing stale-hover/press clearing) and
      // only the modal keys stay targets. Other panels' components are
      // untouched.
      (this.controlRows || []).forEach((button) => this._setButtonInteractive(button, false));
      (this.generalRows || []).forEach((button) => this._setButtonInteractive(button, false));
      (this.recordingRows || []).forEach((button) => this._setButtonInteractive(button, false));
      this._setButtonInteractive(this.tabControlButton, false);
      this._setButtonInteractive(this.tabGeneralButton, false);
      this._setButtonInteractive(this.tabRecordingButton, false);
      (this.keypadButtons || []).forEach((button) => this._setButtonInteractive(button, true));
      this._refreshRaycasters();
      return;
    }
    const controlActive = this.activeTab === 'control';
    const generalActive = this.activeTab === 'general';
    const recordingActive = this.activeTab === 'recording';
    (this.controlRows || []).forEach((button) => {
      const customVisible = button !== this.jointCustomButton && button !== this.endEffectorCustomButton
        || (button.getAttribute('visible') !== false && button.getAttribute('visible') !== 'false');
      this._setButtonInteractive(button, controlActive && customVisible);
    });
    (this.generalRows || []).forEach((button) => {
      const component = button.components && button.components['vr-button'];
      this._setButtonInteractive(button, generalActive && !(component && component.data && component.data.disabled));
    });
    (this.recordingRows || []).forEach((button) => {
      const component = button.components && button.components['vr-button'];
      this._setButtonInteractive(button, recordingActive && !(component && component.data && component.data.disabled));
    });
    // The tab strip stays reachable in normal mode (it must be re-armed
    // after modal exclusivity removed it), while the hidden keypad keys
    // are never raycast targets outside the modal.
    this._setButtonInteractive(this.tabControlButton, true);
    this._setButtonInteractive(this.tabGeneralButton, true);
    this._setButtonInteractive(this.tabRecordingButton, true);
    (this.keypadButtons || []).forEach((button) => this._setButtonInteractive(button, false));
    this._refreshRaycasters();
  },

  _refreshRaycasters: function() {
    // A-Frame caches the object list for a raycaster. Refresh both hand
    // raycasters after changing the clickable selector membership.
    const raycasters = document.querySelectorAll ? document.querySelectorAll('[raycaster]') : [];
    for (let i = 0; i < raycasters.length; i++) {
      const component = raycasters[i].components && raycasters[i].components.raycaster;
      if (component && typeof component.refreshObjects === 'function') component.refreshObjects();
    }
  },

  updateControlControls: function() {
    const setText = (entity, value) => entity?.components['vr-button']?.setText(value);
    setText(this.scaleButton, `Workspace Scale: ${this.workspaceScale.replace(' (Normal)', '').replace(' (Delicate)', '')}`);
    setText(this.triggerModeButton, this.gripperTriggerMode === 'Press Trigger to Open' ? 'Trigger: Open' : 'Trigger: Close');
    setText(this.smoothingButton, `Smooth: ${this.motionSmoothing}`);
    setText(this.gripSpeedButton, `Grip Speed: ${this.gripperSpeedMode}`);
    setText(this.jointClampButton, `Joint: ${this.jointClampMode}`);
    setText(this.endEffectorClampButton, `EE: ${this.endEffectorClampMode}`);
    setText(this.jointCustomButton, `Joint Custom: ${this.jointCustomDeg} ${Number(this.jointCustomDeg) === 1 ? 'degree' : 'degrees'}`);
    setText(this.endEffectorCustomButton, `EE Custom: ${this.endEffectorCustomMm} mm`);
    this.jointCustomButton?.setAttribute('visible', this.jointClampMode === 'Custom');
    this.endEffectorCustomButton?.setAttribute('visible', this.endEffectorClampMode === 'Custom');
    this._layoutContent();
    this._syncInteractiveTargets();
  },

  setButtonDisabled: function(button, disabled) {
    const component = button && button.components && button.components['vr-button'];
    if (component) component.setDisabled(disabled);
  },

  refreshRecordingUi: function() {
    const connected = !!(window.webSocketManager && window.webSocketManager.isConnected);
    const configured = this.backendState.configured;
    const recording = this.backendState.recording;
    const finalized = this.backendState.finalized;
    const pending = !!this.pendingExpected;
    let status = 'not recording';
    let color = '#FFD54F';
    if (!connected) {
      status = 'disconnected'; color = '#EF9A9A';
    } else if (!configured) {
      status = 'no dataset configured'; color = '#EF9A9A';
    } else if (finalized) {
      status = 'dataset finalized'; color = '#90CAF9';
    } else if (this.isCountingDown) {
      status = String(this.countdownValue);
    } else if (pending) {
      status = this.pendingLabel; color = '#CE93D8';
    } else if (this.notice) {
      status = this.notice; color = '#EF9A9A';
    } else if (recording) {
      status = 'recording'; color = '#EF5350';
    }
    this.recordingStatusText?.setAttribute('value', status);
    this.recordingStatusText?.setAttribute('color', color);
    this.autoReturnText?.setAttribute(
      'value', `Auto-return: ${this.backendState.auto_return ? 'On' : 'Off'}`
    );
    const usable = connected && configured && !pending && !this.isCountingDown;
    const recordButton = this.recordButton?.components['vr-button'];
    if (recordButton) {
      recordButton.setText(recording ? 'Stop & Save' : 'Start Recording');
      recordButton.setColor(recording ? '#f44336' : '#4CAF50');
    }
    this.setButtonDisabled(this.recordButton, !usable || finalized);
    this.setButtonDisabled(this.discardButton, !usable || !recording || finalized);
    this.setButtonDisabled(this.finalizeButton, !usable || recording || finalized);
    this._syncInteractiveTargets();
  },

  beginPending: function(label, expected) {
    this.clearPending();
    this.notice = '';
    this.pendingLabel = label;
    this.pendingExpected = expected;
    this.pendingTimer = setTimeout(() => {
      this.pendingTimer = null;
      this.pendingExpected = null;
      this.pendingAudioCue = null;
      this.notice = 'backend did not confirm';
      this.refreshRecordingUi();
    }, 20000);
    this.refreshRecordingUi();
  },

  clearPending: function() {
    if (this.pendingTimer) clearTimeout(this.pendingTimer);
    this.pendingTimer = null;
    this.pendingExpected = null;
    this.pendingLabel = '';
  },

  clearDiscardConfirmation: function() {
    if (this.discardConfirmationTimer) clearTimeout(this.discardConfirmationTimer);
    this.discardConfirmationTimer = null;
    this.discardConfirmation = false;
    this.discardButton?.components['vr-button']?.setText('Discard Episode');
  },

  failPending: function(error) {
    console.error('Dataset action failed:', error);
    this.clearPending();
    this.pendingAudioCue = null;
    this.notice = 'action not sent';
    this.refreshRecordingUi();
  },

  onDatasetState: function(state) {
    if (!this.discardConfirmation) this.notice = '';
    const wasRecording = this.backendState.recording;
    this.backendState = {
      configured: state.configured === true,
      recording: state.recording === true,
      finalized: state.finalized === true,
      auto_return: state.auto_return !== false
    };
    if (!wasRecording && this.backendState.recording && this.pendingAudioCue === 'start') {
      window.telerobotRecordingCues?.recordingStarted();
      this.pendingAudioCue = null;
    } else if (wasRecording && !this.backendState.recording && this.pendingAudioCue === 'stop') {
      window.telerobotRecordingCues?.recordingStopped();
      this.pendingAudioCue = null;
    }
    if (!this.backendState.recording) this.clearDiscardConfirmation();
    if (this.pendingExpected && (
      this.pendingExpected(this.backendState) || !this.backendState.configured || this.backendState.finalized
    )) this.clearPending();
    this.refreshRecordingUi();
  },

  onRecordAction: function() {
    if (this.backendState.recording) this.onStopAction();
    else this.onStartAction();
  },

  onStartAction: function() {
    if (this.isCountingDown || this.backendState.recording) return;
    this.isCountingDown = true;
    this.countdownValue = 3;
    window.telerobotRecordingCues?.countdown(this.countdownValue);
    this.refreshRecordingUi();
    this.countdownTimer = setInterval(() => {
      this.countdownValue -= 1;
      if (this.countdownValue > 0) {
        window.telerobotRecordingCues?.countdown(this.countdownValue);
        this.refreshRecordingUi();
        return;
      }
      clearInterval(this.countdownTimer);
      this.countdownTimer = null;
      this.isCountingDown = false;
      this.pendingAudioCue = 'start';
      this.beginPending('starting...', state => state.recording);
      window.webSocketManager.triggerAction('start_episode').catch(error => this.failPending(error));
    }, 1000);
  },

  onStopAction: function() {
    if (!this.backendState.recording) return;
    this.pendingAudioCue = 'stop';
    this.beginPending(this.backendState.auto_return ? 'saving & resetting...' : 'saving...', state => !state.recording);
    window.webSocketManager.triggerAction('stop_episode').catch(error => this.failPending(error));
  },

  onExternalStopRequested: function() {
    if (!this.backendState.recording || this.pendingExpected) return;
    this.pendingAudioCue = 'stop';
    this.beginPending(this.backendState.auto_return ? 'saving & resetting...' : 'saving...', state => !state.recording);
  },

  onDiscardAction: function() {
    if (!this.backendState.recording) return;
    if (!this.discardConfirmation) {
      this.discardConfirmation = true;
      this.notice = 'press Discard again to confirm';
      this.discardButton?.components['vr-button']?.setText('Confirm Discard');
      this.discardConfirmationTimer = setTimeout(() => {
        this.clearDiscardConfirmation();
        this.notice = '';
        this.refreshRecordingUi();
      }, 5000);
      this.refreshRecordingUi();
      return;
    }
    this.clearDiscardConfirmation();
    this.beginPending(this.backendState.auto_return ? 'discarding & resetting...' : 'discarding...', state => !state.recording);
    window.webSocketManager.triggerAction('discard_episode').catch(error => this.failPending(error));
  },

  onFinalizeAction: function() {
    if (this.backendState.recording || this.backendState.finalized) return;
    this.beginPending('finalizing...', state => state.finalized);
    window.webSocketManager.triggerAction('save_dataset').catch(error => this.failPending(error));
  },

  loadVisibility: function(key) {
    try { return window.localStorage.getItem(key) !== 'false'; }
    catch (_error) { return true; }
  },

  createWindowControls: function() {
    // Kept as a compatibility no-op for callers from older scene code. The
    // controls now live in the General tab and are part of this.panel.
    this.applyWindowVisibility();
  },

  applyWindowVisibility: function() {
    const cameras = document.querySelector('#panel-container');
    const terminal = document.querySelector('#terminal-panel');
    if (cameras) cameras.setAttribute('visible', this.cameraVisible);
    if (terminal) terminal.setAttribute('visible', this.terminalVisible);
    const cameraButton = this.cameraVisibilityButton?.components['vr-button'];
    const terminalButton = this.terminalVisibilityButton?.components['vr-button'];
    if (cameraButton) cameraButton.setText(this.cameraVisible ? 'Hide Cameras' : 'Show Cameras');
    if (terminalButton) terminalButton.setText(this.terminalVisible ? 'Hide Log' : 'Show Log');
  },

  onCameraVisibilityToggle: function() {
    this.cameraVisible = !this.cameraVisible;
    try { window.localStorage.setItem('telerobot.cameraPanelVisible', String(this.cameraVisible)); }
    catch (_error) {}
    this.applyWindowVisibility();
  },

  onTerminalVisibilityToggle: function() {
    this.terminalVisible = !this.terminalVisible;
    try { window.localStorage.setItem('telerobot.terminalPanelVisible', String(this.terminalVisible)); }
    catch (_error) {}
    this.applyWindowVisibility();
  },

  onCameraRefresh: async function() {
    const button = this.cameraRefreshButton?.components['vr-button'];
    if (button) { button.setDisabled(true); button.setText('Refreshing...'); }
    try {
      const panel = document.querySelector('#panel-container')?.components['video-panel'];
      if (panel) await panel.refresh(true);
    } finally {
      if (button) { button.setDisabled(false); button.setText('Refresh Cameras'); }
    }
  },

  onConnectButtonAction: async function(event) {
    if (!window.webSocketManager) {
      console.warn('⚠️ WebSocket manager not available');
      return;
    }
    
    try {
      const connected = await window.webSocketManager.toggleConnection();
      console.log(`🔌 WebSocket ${connected ? 'connected' : 'disconnected'}`);
    } catch (error) {
      console.error('❌ Connection error:', error);
    }
  },

  onConnectButtonPress: function() {
    // Disconnect is activated with the same trigger used for gripper
    // control. Suppress and neutralize that trigger as soon as the button
    // press is accepted, before the release fires button-action.
    if (
      window.webSocketManager &&
      window.webSocketManager.isConnected &&
      typeof window.webSocketManager.prepareIntentionalDisconnect === 'function'
    ) {
      window.webSocketManager.prepareIntentionalDisconnect();
    }
  },

  sendCurrentRuntimeSettings: function() {
    if (!window.webSocketManager) {
      console.warn('⚠️ WebSocket manager not available');
      return;
    }

    if (!window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; runtime settings not sent');
      return;
    }

    window.webSocketManager.sendRuntimeSettings(
      this.workspaceScale,
      this.gripperTriggerMode,
      this.motionSmoothing,
      this.gripperSpeedMode,
      this.clampSettingsDirty ? {
        joint_movement_clamp: this.jointClampMode,
        joint_movement_clamp_custom_deg: this.jointCustomDeg,
        end_effector_movement_clamp: this.endEffectorClampMode,
        end_effector_movement_clamp_custom_mm: this.endEffectorCustomMm
      } : {}
    );
  },

  onJointClampButtonAction: function() {
    const index = this.jointClampModes.indexOf(this.jointClampMode);
    this.jointClampMode = this.jointClampModes[(index + 1) % this.jointClampModes.length];
    this.clampSettingsDirty = true;
    this.updateControlControls(); this.sendCurrentRuntimeSettings();
  },

  onEndEffectorClampButtonAction: function() {
    const index = this.endEffectorClampModes.indexOf(this.endEffectorClampMode);
    this.endEffectorClampMode = this.endEffectorClampModes[(index + 1) % this.endEffectorClampModes.length];
    this.clampSettingsDirty = true;
    this.updateControlControls(); this.sendCurrentRuntimeSettings();
  },

  onJointCustomButtonAction: function() {
    this._openKeypad('joint');
  },

  onEndEffectorCustomButtonAction: function() {
    this._openKeypad('ee');
  },

  _openKeypad: function(field) {
    // Opening the keypad never sends settings; only a valid Apply does.
    // The display is pre-filled with the current stored value.
    this.keypadField = field === 'ee' ? 'ee' : 'joint';
    this.keypadText = String(this.keypadField === 'ee' ? this.endEffectorCustomMm : this.jointCustomDeg);
    this.keypadOpen = true;
    if (this.keypadTitleText) {
      this.keypadTitleText.setAttribute('value', this.keypadField === 'ee' ? 'EE Custom (mm)' : 'Joint Custom (°)');
    }
    if (this.keypadErrorText) this.keypadErrorText.setAttribute('value', '');
    this._updateKeypadDisplay();
    this._layoutContent();
    this._syncInteractiveTargets();
  },

  _closeKeypad: function() {
    this.keypadOpen = false;
    this.keypadField = null;
    this.keypadText = '';
    if (this.keypadErrorText) this.keypadErrorText.setAttribute('value', '');
    // Restores the previous tab layout and the normal interactive set
    // without changing the active tab.
    this.updateControlControls();
  },

  _onKeypadInput: function(label) {
    if (!this.keypadOpen) return;
    if (label === 'Back') {
      this.keypadText = this.keypadText.slice(0, -1);
    } else if (label === 'Clear') {
      this.keypadText = '';
    } else {
      // Guard the display length so the typed value fits the panel width.
      if (this.keypadText.length >= 7) return;
      this.keypadText += label;
    }
    // Typing only mutates the display string; it never sends settings and
    // never touches the stored custom values.
    if (this.keypadErrorText) this.keypadErrorText.setAttribute('value', '');
    this._updateKeypadDisplay();
  },

  _parseKeypadValue: function(text, field) {
    if (!/^\d+(\.\d+)?$/.test(text || '')) return { ok: false };
    const value = Number(text);
    const min = field === 'ee' ? 1 : 0.1;
    const max = field === 'ee' ? 1000 : 100;
    if (!Number.isFinite(value) || value < min || value > max) return { ok: false };
    return { ok: true, value };
  },

  onKeypadApply: function() {
    if (!this.keypadOpen) return;
    const parsed = this._parseKeypadValue(this.keypadText, this.keypadField);
    if (!parsed.ok) {
      // Keep the modal open and editable; nothing is sent.
      if (this.keypadErrorText) {
        this.keypadErrorText.setAttribute('value', this.keypadField === 'ee'
          ? 'Invalid: enter 1–1000 mm'
          : 'Invalid: enter 0.1–100°');
      }
      return;
    }
    if (this.keypadField === 'ee') this.endEffectorCustomMm = parsed.value;
    else this.jointCustomDeg = parsed.value;
    this.clampSettingsDirty = true;
    this._closeKeypad();
    this.sendCurrentRuntimeSettings();
  },

  onKeypadCancel: function() {
    if (!this.keypadOpen) return;
    // Discard the typed string; the stored value is untouched, nothing sent.
    this._closeKeypad();
  },

  _updateKeypadDisplay: function() {
    if (this.keypadDisplayText) this.keypadDisplayText.setAttribute('value', this.keypadText);
  },

  onScaleButtonAction: function(event) {
    const scales = ['1:1 (Normal)', '2:1 (Delicate)'];
    const currentIndex = scales.indexOf(this.workspaceScale);
    this.workspaceScale = scales[(currentIndex + 1) % scales.length];

    const buttonComponent = this.scaleButton.components['vr-button'];
    if (buttonComponent) {
      const labels = {
        '1:1 (Normal)': ['Workspace Scale: 1:1', '#3F51B5'],
        '2:1 (Delicate)': ['Workspace Scale: 2:1', '#2196F3']
      };
      const [label, color] = labels[this.workspaceScale];
      buttonComponent.setText(label);
      buttonComponent.setColor(color);
    }

    this.sendCurrentRuntimeSettings();
  },

  onTriggerModeButtonAction: function(event) {
    this.gripperTriggerMode = this.gripperTriggerMode === 'Press Trigger to Close'
      ? 'Press Trigger to Open'
      : 'Press Trigger to Close';

    const buttonComponent = this.triggerModeButton.components['vr-button'];
    if (buttonComponent) {
      const isOpen = this.gripperTriggerMode === 'Press Trigger to Open';
      buttonComponent.setText(isOpen ? 'Trigger: Open' : 'Trigger: Close');
      buttonComponent.setColor(isOpen ? '#E91E63' : '#9C27B0');
    }

    this.sendCurrentRuntimeSettings();
  },

  onSmoothingButtonAction: function(event) {
    const currentIndex = this.motionSmoothingPresets.indexOf(this.motionSmoothing);
    const nextIndex = (currentIndex + 1) % this.motionSmoothingPresets.length;
    this.motionSmoothing = this.motionSmoothingPresets[nextIndex];

    const buttonComponent = this.smoothingButton.components['vr-button'];
    if (buttonComponent) {
      buttonComponent.setText(`Smooth: ${this.motionSmoothing}`);
      const colors = {
        'Off': '#00BCD4',
        'Light': '#4CAF50',
        'Balanced': '#2196F3',
        'Smooth': '#FF9800',
        'Very Smooth': '#E91E63'
      };
      buttonComponent.setColor(colors[this.motionSmoothing] || '#00BCD4');
    }

    this.sendCurrentRuntimeSettings();
  },

  onGripSpeedButtonAction: function(event) {
    this.gripperSpeedMode = this.gripperSpeedMode === 'Normal' ? 'Slow' : 'Normal';

    const buttonComponent = this.gripSpeedButton.components['vr-button'];
    if (buttonComponent) {
      const isSlow = this.gripperSpeedMode === 'Slow';
      buttonComponent.setText(isSlow ? 'Grip Speed: Slow' : 'Grip Speed: Normal');
      buttonComponent.setColor(isSlow ? '#FF5722' : '#009688');
    }

    this.sendCurrentRuntimeSettings();
  },

  onResetButtonAction: async function(event) {
    // Prevent multiple reset triggers
    if (this.isResetting) {
      return;
    }
    
    if (!window.webSocketManager) {
      console.warn('⚠️ WebSocket manager not available');
      return;
    }
    
    if (!window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected');
      return;
    }
    
    this.isResetting = true;
    
    // Disable button during reset
    const buttonComponent = this.resetButton.components['vr-button'];
    if (buttonComponent) {
      buttonComponent.setDisabled(true);
      buttonComponent.setText('...');
    }
    
    try {
      await window.webSocketManager.triggerAction('reset', 2000);
      console.log('🔄 Reset complete');
    } catch (error) {
      console.error('❌ Reset error:', error);
    } finally {
      this.isResetting = false;
      if (buttonComponent) {
        buttonComponent.setDisabled(false);
        buttonComponent.setText('Reset: Hold Right Stick');
      }
    }
  },

  _setAllPanelsLocked: function(locked) {
    window.panelsLocked = locked;
    var panels = window._panelElements || [];
    for (var i = 0; i < panels.length; i++) {
      if (!panels[i]) continue;
      if (locked) {
        panels[i].setAttribute('grabbable', 'startButtons: none; endButtons: none');
      } else {
        panels[i].setAttribute('grabbable', 'startButtons: triggerdown; endButtons: triggerup');
      }
    }
  },

  onLockButtonAction: function(event) {
    var locked = !window.panelsLocked;
    this._setAllPanelsLocked(locked);
    var btn = this.lockButton.components['vr-button'];
    if (btn) {
      btn.setText(locked ? 'Panels: Locked' : 'Panels: Moveable');
      btn.setColor(locked ? '#795548' : '#FF5722');
    }
  },

  onConnectionChange: function(status) {
    // A live connection update cancels any pending reject-ack restore.
    if (this._statusRestoreTimer) {
      clearTimeout(this._statusRestoreTimer);
      this._statusRestoreTimer = null;
    }
    const isConnected = status === 'connected';
    const isConnecting = status === 'connecting';

    // Update status indicator
    const statusColor = isConnecting ? '#ffaa00' : (isConnected ? '#44ff44' : '#ff4444');
    this.statusIndicator.setAttribute('color', statusColor);
    
    // Update status text
    const statusLabel = isConnecting ? 'Connecting...' : (isConnected ? 'Connected' : 'Disconnected');
    this.statusText.setAttribute('value', statusLabel);
    
    // Update connect button
    const buttonComponent = this.connectButton.components['vr-button'];
    if (buttonComponent) {
      if (isConnecting) {
        buttonComponent.setDisabled(true);
        buttonComponent.setText('...');
      } else if (isConnected) {
        buttonComponent.setDisabled(false);
        buttonComponent.setColor('#f44336'); // Red for disconnect
        buttonComponent.setText('Disconnect');
      } else {
        buttonComponent.setDisabled(false);
        buttonComponent.setColor('#4CAF50'); // Green for connect
        buttonComponent.setText('Connect');
      }
    }
    
    // Reset is intentionally not clickable from the virtual UI anymore.
    // Trigger is used for gripper control, so reset is handled by right
    // thumbstick click-hold instead.
    const resetButtonComponent = this.resetButton.components['vr-button'];
    if (resetButtonComponent && !this.isResetting) {
      resetButtonComponent.setDisabled(true);
      resetButtonComponent.setText('Reset: Hold Right Stick');
    }
    if (status !== 'connected') {
      if (this.countdownTimer) clearInterval(this.countdownTimer);
      this.countdownTimer = null;
      this.isCountingDown = false;
      this.pendingAudioCue = null;
      this.clearPending();
      this.clearDiscardConfirmation();
    } else if (window.webSocketManager && typeof window.webSocketManager.requestDatasetState === 'function') {
      window.webSocketManager.requestDatasetState();
    }
    this.refreshRecordingUi();
  },

  remove: function() {
    if (this._statusRestoreTimer) {
      clearTimeout(this._statusRestoreTimer);
      this._statusRestoreTimer = null;
    }
    if (window.webSocketManager) {
      window.webSocketManager.removeConnectionChangeListener(this.onConnectionChange);
    }
    const removeAction = (button, fallback) => {
      if (button) button.removeEventListener('button-action', button._websocketPanelActionHandler || fallback);
    };
    removeAction(this.connectButton, this.onConnectButtonAction);
    this.connectButton.removeEventListener('button-press', this.onConnectButtonPress);
    if (this.scaleButton) {
      removeAction(this.scaleButton, this.onScaleButtonAction);
    }
    if (this.triggerModeButton) {
      removeAction(this.triggerModeButton, this.onTriggerModeButtonAction);
    }
    if (this.smoothingButton) {
      removeAction(this.smoothingButton, this.onSmoothingButtonAction);
    }
    if (this.gripSpeedButton) {
      removeAction(this.gripSpeedButton, this.onGripSpeedButtonAction);
    }
    removeAction(this.jointClampButton, this.onJointClampButtonAction);
    removeAction(this.endEffectorClampButton, this.onEndEffectorClampButtonAction);
    removeAction(this.jointCustomButton, this.onJointCustomButtonAction);
    removeAction(this.endEffectorCustomButton, this.onEndEffectorCustomButtonAction);
    (this.keypadButtons || []).forEach((button) => {
      if (button) button.removeEventListener('button-action', button._websocketPanelActionHandler);
    });
    this.keypadOpen = false;
    // Reset virtual button has no action listener; reset uses thumbstick hold.
    if (this.lockButton) {
      removeAction(this.lockButton, this.onLockButtonAction);
    }
    removeAction(this.cameraVisibilityButton, this.onCameraVisibilityToggle);
    removeAction(this.terminalVisibilityButton, this.onTerminalVisibilityToggle);
    removeAction(this.cameraRefreshButton, this.onCameraRefresh);
    removeAction(this.tabControlButton, this.onControlTabAction);
    removeAction(this.tabGeneralButton, this.onGeneralTabAction);
    removeAction(this.tabRecordingButton, this.onRecordingTabAction);
    removeAction(this.recordButton, this.onRecordAction);
    removeAction(this.discardButton, this.onDiscardAction);
    removeAction(this.finalizeButton, this.onFinalizeAction);
    if (this.countdownTimer) clearInterval(this.countdownTimer);
    this.clearPending();
    this.clearDiscardConfirmation();
    if (window.webSocketManager && typeof window.webSocketManager.removeDatasetStateListener === 'function') {
      window.webSocketManager.removeDatasetStateListener(this.onDatasetState);
    }
    window.removeEventListener('telerobot-runtime-settings', this.onRuntimeSettingsState);
    window.removeEventListener('telerobot-runtime-settings-ack', this.onRuntimeSettingsAck);
    window.removeEventListener('telerobot-ar-unsupported', this.onArUnsupported);
    window.removeEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    if (this.panel && this.onPanelGrabEnd) {
      this.panel.removeEventListener('grab-end', this.onPanelGrabEnd);
    }

    if (this.panel && this.panel.parentNode) {
      this.panel.parentNode.removeChild(this.panel);
    }
  }
});
