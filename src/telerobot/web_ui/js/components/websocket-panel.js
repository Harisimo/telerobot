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
    this.wristPivotCompensation = 'Off';
    this.wristPivotModes = ['Off', 'On'];
    this.naturalWristArc = 'Off';
    this.jointClampMode = 'High';
    this.endEffectorClampMode = 'High';
    this.jointClampModes = ['Off', 'Low', 'Medium', 'High', 'Custom'];
    this.endEffectorClampModes = ['Off', 'Low', 'Medium', 'High', 'Custom'];
    this.jointCustomDeg = 10;
    this.endEffectorCustomMm = 100;
    this.clampSettingsDirty = false;
    this.runtimeSettingsHydrated = false;
    this.runtimeSettingsRevision = -1;
    // B7 Phase D: configurable controller mapping (Quest/WebXR panel UI).
    // controlBindings is null until authoritative state hydrates it or the
    // user edits it; the null (not a default object) is what keeps
    // pre-hydration packets from clobbering a stored Custom map.
    this.controlScheme = 'Standard';
    this.controlBindings = null;
    this.controlSettingsDirty = false;
    this.controlSettingsHydrated = false;
    // B7 authoritative-display: scheme/bindings taps stage a pending change
    // and send it WITHOUT mutating the displayed values. The pending state
    // disables the scheme row, the Edit row, and the mapping rows until the
    // next authoritative state/ack for the send arrives, the connection
    // changes, or the bounded watchdog fires. Displayed values are only
    // ever written from authoritative state/ack, so rejection restore is
    // just re-enabling (the restore itself already exists).
    this.controlMappingPending = null;
    this.controlMappingPendingMs = 2000;
    this._pendingOpenMappingOnCustom = false;
    // Watchdog-era flag: set when a staged mapping send is never confirmed,
    // cleared by the next authoritative mapping hydration. While set the
    // mapping sub-panel shows an explicit "not confirmed" warning instead of
    // silently re-enabling.
    this.controlMappingUnconfirmed = false;
    // Dedicated Controller Mapping sub-panel (modal like keypad/calibration).
    this.mappingOpen = false;
    // Requirement 13 contextual rows: true while the EFFECTIVE mapping uses
    // the corresponding gripper action. Hidden rows keep stored values.
    this.triggerRowVisible = true;
    this.gripSpeedRowVisible = true;
    // Fixed sub-panel content: one row per supported input in display order,
    // with short VR-readable labels on both sides of the colon.
    this.mappingInputOrder = [
      'grip', 'trigger', 'face_primary', 'face_secondary',
      'thumbstick_left', 'thumbstick_right', 'thumbstick_up',
      'thumbstick_down', 'thumbstick_x'
    ];
    this.mappingInputLabels = {
      grip: 'Grip',
      trigger: 'Trigger',
      face_primary: 'A / X',
      face_secondary: 'B / Y',
      thumbstick_left: 'Thumbstick Left',
      thumbstick_right: 'Thumbstick Right',
      thumbstick_up: 'Thumbstick Up',
      thumbstick_down: 'Thumbstick Down',
      thumbstick_x: 'Thumbstick X'
    };
    this.mappingActionLabels = {
      none: 'None',
      engage: 'Engage / Clutch',
      gripper_analog: 'Gripper Analog',
      gripper_open: 'Gripper Open',
      gripper_close: 'Gripper Close',
      wrist_roll_analog: 'Wrist Roll Analog',
      wrist_roll_left: 'Wrist Roll Left',
      wrist_roll_right: 'Wrist Roll Right'
    };
    // In-scene numeric keypad for Custom clamp entry. The keypad modal is
    // created once in createPanel and reused; typing into it never sends
    // settings and never mutates the stored custom values.
    this.keypadOpen = false;
    this.keypadField = null;
    this.keypadText = '';

    // Wrist-pivot calibration is a bounded, UI-only workflow.  It never
    // enters the controller action pipeline and never changes live mapping.
    this.calibrationOpen = false;
    this.calibrationHand = 'right';
    this.calibrationPhase = 'idle';
    this.calibrationResult = null;
    this.calibrationExpectedResult = false;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this.calibrationState = (window.webSocketManager && window.webSocketManager.wristPivotCalibrations) || {};
    this.calibrationCountdownTimer = null;
    this.calibrationCountdownValue = 0;
    this.calibrationCapturePhase = 0;
    this.calibrationCaptureTotalPhases = 3;
    this.calibrationCaptureRemainingMs = 0;
    this.calibrationHomeGuide = null;
    this.calibrationHomeCaptured = false;
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    this.calibrationMotionCues = [
      { title: 'TURN A DOORKNOB', line1: 'Twist the controller left and right like a doorknob.', line2: 'Stay close to the HOME box. Small movement is normal.', capture: 'Twist left and right.' },
      { title: 'NOD UP AND DOWN', line1: 'Point the controller up and down with your wrist.', line2: 'Stay close to the HOME box. Small movement is normal.', capture: 'Point up and down.' },
      { title: 'SWEEP LEFT AND RIGHT', line1: 'Sweep the controller left and right with your wrist.', line2: 'Stay close to the HOME box. Small movement is normal.', capture: 'Sweep left and right.' }
    ];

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
    this.onControlSchemeButtonAction = this.onControlSchemeButtonAction.bind(this);
    this.onEditMappingAction = this.onEditMappingAction.bind(this);
    this.onMappingDoneAction = this.onMappingDoneAction.bind(this);
    this.onWristPivotCompensationButtonAction = this.onWristPivotCompensationButtonAction.bind(this);
    this.onNaturalWristArcButtonAction = this.onNaturalWristArcButtonAction.bind(this);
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
    this.onWristPivotResult = this.onWristPivotResult.bind(this);
    this.onWristPivotSaved = this.onWristPivotSaved.bind(this);
    this.onWristPivotCleared = this.onWristPivotCleared.bind(this);
    this.onWristPivotCaptureFailed = this.onWristPivotCaptureFailed.bind(this);
    this.onWristPivotCaptureStarted = this.onWristPivotCaptureStarted.bind(this);
    this.onWristPivotCapturePhase = this.onWristPivotCapturePhase.bind(this);
    this.onWristPivotCaptureCountdown = this.onWristPivotCaptureCountdown.bind(this);
    this.onWristPivotCaptureGo = this.onWristPivotCaptureGo.bind(this);
    this.onWristPivotCaptureProcessing = this.onWristPivotCaptureProcessing.bind(this);
    this.onWristPivotCaptureProgress = this.onWristPivotCaptureProgress.bind(this);
    this.onWristPivotHomeCaptured = this.onWristPivotHomeCaptured.bind(this);
    this.onWristPivotHomeReadiness = this.onWristPivotHomeReadiness.bind(this);
    this.onWristPivotState = this.onWristPivotState.bind(this);
    this.onWristPivotButtonAction = this.onWristPivotButtonAction.bind(this);
    this.onCalibrationHandAction = this.onCalibrationHandAction.bind(this);
    this.onCalibrationStartAction = this.onCalibrationStartAction.bind(this);
    this.onCalibrationReadyAction = this.onCalibrationReadyAction.bind(this);
    this.onCalibrationSaveAction = this.onCalibrationSaveAction.bind(this);
    this.onCalibrationRetryAction = this.onCalibrationRetryAction.bind(this);
    this.onCalibrationCancelAction = this.onCalibrationCancelAction.bind(this);
    this.onCalibrationClearAction = this.onCalibrationClearAction.bind(this);
    this.onPanelGrabEnd = this.onPanelGrabEnd.bind(this);
    this.onPanelGrabStart = this.onPanelGrabStart.bind(this);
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
    window.addEventListener('telerobot-wrist-pivot-state', this.onWristPivotState);
    window.addEventListener('telerobot-wrist-pivot-result', this.onWristPivotResult);
    window.addEventListener('telerobot-wrist-pivot-saved', this.onWristPivotSaved);
    window.addEventListener('telerobot-wrist-pivot-cleared', this.onWristPivotCleared);
    window.addEventListener('telerobot-wrist-pivot-capture-failed', this.onWristPivotCaptureFailed);
    window.addEventListener('telerobot-wrist-pivot-capture-started', this.onWristPivotCaptureStarted);
    window.addEventListener('telerobot-wrist-pivot-capture-phase', this.onWristPivotCapturePhase);
    window.addEventListener('telerobot-wrist-pivot-capture-countdown', this.onWristPivotCaptureCountdown);
    window.addEventListener('telerobot-wrist-pivot-capture-go', this.onWristPivotCaptureGo);
    window.addEventListener('telerobot-wrist-pivot-capture-processing', this.onWristPivotCaptureProcessing);
    window.addEventListener('telerobot-wrist-pivot-capture-progress', this.onWristPivotCaptureProgress);
    window.addEventListener('telerobot-wrist-pivot-home-captured', this.onWristPivotHomeCaptured);
    window.addEventListener('telerobot-wrist-pivot-home-readiness', this.onWristPivotHomeReadiness);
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
    if (settings.wrist_pivot_compensation !== undefined) {
      // Normalized to the Off/On contract (legacy "Full" reads as "On");
      // invalid values fall back to "Off" so the display never goes stale.
      this.wristPivotCompensation = this._normalizeWristPivotMode(settings.wrist_pivot_compensation);
    }
    if (settings.natural_wrist_arc === 'On' || settings.natural_wrist_arc === 'Off') this.naturalWristArc = settings.natural_wrist_arc;
    // Canonical exclusion for display: Arc On forces pivot Off locally.
    if (this.naturalWristArc === 'On') this.wristPivotCompensation = 'Off';
    if (typeof settings.joint_movement_clamp === 'string') this.jointClampMode = settings.joint_movement_clamp;
    if (Number.isFinite(Number(settings.joint_movement_clamp_custom_deg))) this.jointCustomDeg = Number(settings.joint_movement_clamp_custom_deg);
    if (typeof settings.end_effector_movement_clamp === 'string') this.endEffectorClampMode = settings.end_effector_movement_clamp;
    if (Number.isFinite(Number(settings.end_effector_movement_clamp_custom_cm))) this.endEffectorCustomMm = Number(settings.end_effector_movement_clamp_custom_cm) * 10;
    if (typeof settings.joint_movement_clamp === 'string'
      || typeof settings.end_effector_movement_clamp === 'string') {
      this.runtimeSettingsHydrated = true;
    }
    // B7 Phase D hydration (same revision guard as above: stale packets
    // already returned early). Unknown scheme tokens are ignored so a corrupt
    // push can never clobber the displayed scheme; bindings arrive as a plain
    // copy. Either key marks the mapping hydrated for the send gate below.
    // This is the ONLY writer of the displayed scheme/bindings: taps stage
    // a pending send and the display flips here, when the authoritative
    // state/ack for that send arrives.
    let mappingHydrated = false;
    let mappingMatchesStaged = false;
    {
      const bindingLib = this._bindingsLib();
      const knownSchemes = (bindingLib && bindingLib.SCHEMES) || ['Standard', 'Alternative', 'Custom'];
      if (typeof settings.control_scheme === 'string' && knownSchemes.indexOf(settings.control_scheme) !== -1) {
        this.controlScheme = settings.control_scheme;
        mappingHydrated = true;
      }
      if (settings.control_bindings && typeof settings.control_bindings === 'object'
        && !Array.isArray(settings.control_bindings)) {
        // Keep only known input ids with string values: unknown/non-string
        // entries would be rejected by the backend on every later send until
        // the next state heals the draft.
        const knownInputs = (bindingLib && Array.isArray(bindingLib.INPUT_IDS) && bindingLib.INPUT_IDS.length)
          ? bindingLib.INPUT_IDS
          : this.mappingInputOrder;
        const mappingCopy = {};
        for (const key of Object.keys(settings.control_bindings)) {
          if (knownInputs.indexOf(key) !== -1 && typeof settings.control_bindings[key] === 'string') {
            mappingCopy[key] = settings.control_bindings[key];
          }
        }
        this.controlBindings = mappingCopy;
        mappingHydrated = true;
      }
      if (mappingHydrated) {
        this.controlSettingsHydrated = true;
        // Any authoritative mapping hydration verifies the display, clearing
        // a watchdog-era "not confirmed" warning.
        this.controlMappingUnconfirmed = false;
        if (this.controlMappingPending) {
          mappingMatchesStaged = this._displayedMappingMatchesStaged();
        }
      }
    }
    if (this.controlMappingPending && mappingMatchesStaged) {
      // The authoritative broadcast confirms THIS staged send: adopt the
      // applied values (done above, including rejection restore) and
      // re-enable the rows. An unrelated state (different scheme/bindings)
      // updates the display but leaves the pending send armed.
      this._endMappingPending();
      if (this._pendingOpenMappingOnCustom && this.controlScheme === 'Custom' && !this.mappingOpen) {
        this._openMapping();
      }
      this._pendingOpenMappingOnCustom = false;
    }
    this.updateControlControls();
  },

  onRuntimeSettingsAck: function(event) {
    const ack = event?.detail || {};
    const revision = Number(ack.revision);
    if (Number.isFinite(revision) && revision < this.runtimeSettingsRevision) return;
    // Rejections also carry the authoritative all-eight-field state. Apply it
    // EXACTLY ONCE before displaying the error so a failed request cannot
    // leave controls visually advertising an unapplied value.
    this.onRuntimeSettingsState(event);
    // The ack confirms the staged mapping send (accepted or rejected): the
    // display now shows the authoritative values, so any pending send is
    // over even when the broadcast did not match the staged values.
    if (this.controlMappingPending) {
      this._endMappingPending();
    }
    if (this._pendingOpenMappingOnCustom && this.controlScheme === 'Custom' && !this.mappingOpen) {
      this._openMapping();
    }
    this._pendingOpenMappingOnCustom = false;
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

  onWristPivotState: function(event) {
    const state = event?.detail || {};
    const calibrations = state.calibrations;
    if (calibrations && typeof calibrations === 'object') {
      this.calibrationState = calibrations;
      this.updateControlControls();
      this._updateCalibrationUi();
    }
  },

  onWristPivotResult: function(event) {
    if (!this.calibrationOpen || this.calibrationPhase !== 'processing' || !this.calibrationExpectedResult) return;
    const result = event?.detail || {};
    this.calibrationExpectedResult = false;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this.calibrationPhase = result.valid ? 'result' : 'error';
    this.calibrationResult = result;
    this._updateCalibrationUi();
  },

  onWristPivotSaved: function(event) {
    const result = event?.detail || {};
    if (!this.calibrationOpen || this.calibrationPhase !== 'result' || !this.calibrationExpectedSave
      || (result.hand && result.hand !== this.calibrationHand)) return;
    this.calibrationExpectedSave = false;
    if (result.valid) {
      this.calibrationState = this.calibrationState || {};
      this.calibrationState[result.hand] = result.calibration;
      this.updateControlControls();
      this.calibrationPhase = 'saved';
      this.calibrationResult = null;
      // Saving is the successful exit path: release the suspension and
      // restore the exact tab/layout/raycast state that opened the wizard.
      this.onCalibrationCancelAction();
      return;
    } else {
      this.calibrationPhase = 'error';
      this.calibrationResult = result;
    }
    this._updateCalibrationUi();
  },

  onWristPivotCleared: function(event) {
    const result = event?.detail || {};
    if (!this.calibrationOpen || !['result', 'cleared'].includes(this.calibrationPhase)
      || !this.calibrationExpectedClear
      || (result.hand && result.hand !== this.calibrationHand)) return;
    this.calibrationExpectedClear = false;
    if (result.valid) {
      this.calibrationState = this.calibrationState || {};
      delete this.calibrationState[result.hand];
      this.updateControlControls();
      this.calibrationPhase = 'cleared';
      this.calibrationResult = null;
    } else {
      this.calibrationPhase = 'error';
      this.calibrationResult = result;
    }
    this._updateCalibrationUi();
  },

  onWristPivotCaptureFailed: function(event) {
    this._removeCalibrationHomeGuide();
    this.calibrationHomeCaptured = false;
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    this._stopCalibrationCountdown();
    if (typeof window.webSocketManager?.setWristPivotCalibrationActive === 'function') {
      window.webSocketManager.setWristPivotCalibrationActive(false);
    }
    this.calibrationCapturePhase = 0;
    this.calibrationCaptureRemainingMs = 0;
    this.calibrationExpectedResult = false;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this.calibrationPhase = 'error';
    this.calibrationResult = { valid: false, reason: event?.detail?.reason || 'capture failed' };
    this._updateCalibrationUi();
  },

  onWristPivotCaptureStarted: function(event) {
    const detail = event?.detail || {};
    this.calibrationCapturePhase = Number(detail.phase) || 0;
    this.calibrationCaptureTotalPhases = Number(detail.totalPhases) || 3;
    this.calibrationCaptureRemainingMs = Number.isFinite(Number(detail.remainingMs)) ? Number(detail.remainingMs) : 0;
    this.calibrationHomeCaptured = false;
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    this.calibrationPhase = detail.home ? 'set_home_wait' : 'instruction';
    this._updateCalibrationUi();
  },

  onWristPivotCapturePhase: function(event) {
    const detail = event?.detail || {};
    this.calibrationCapturePhase = Number(detail.phase) || this.calibrationCapturePhase;
    this.calibrationCaptureTotalPhases = Number(detail.totalPhases) || this.calibrationCaptureTotalPhases;
    this.calibrationCaptureRemainingMs = Number.isFinite(Number(detail.remainingMs)) ? Number(detail.remainingMs) : 0;
    if (detail.stage === 'set_home_wait') this.calibrationPhase = 'set_home_wait';
    else if (detail.stage === 'instruction') {
      this.calibrationPhase = 'instruction';
      this.calibrationHomeReady = true;
      this.calibrationHomeWarning = '';
    }
    this._updateCalibrationUi();
  },

  onWristPivotCaptureCountdown: function(event) {
    const detail = event?.detail || {};
    this.calibrationCapturePhase = Number(detail.phase) || this.calibrationCapturePhase;
    this.calibrationCaptureTotalPhases = Number(detail.totalPhases) || this.calibrationCaptureTotalPhases;
    this.calibrationCountdownValue = detail.value ?? 0;
    this.calibrationCaptureRemainingMs = Number(detail.remainingMs) || 1000;
    this.calibrationPhase = detail.home ? 'home_countdown' : 'countdown';
    this.calibrationHomeWarning = '';
    this._updateCalibrationUi();
  },

  onWristPivotCaptureGo: function(event) {
    const detail = event?.detail || {};
    this.calibrationCapturePhase = Number(detail.phase) || this.calibrationCapturePhase;
    this.calibrationCaptureTotalPhases = Number(detail.totalPhases) || this.calibrationCaptureTotalPhases;
    this.calibrationCaptureRemainingMs = Number(detail.remainingMs) || 1000;
    this.calibrationCountdownValue = 'GO!';
    // GO is a countdown presentation. The manager does not enter CAPTURE
    // until this state is gone, so sampling/progress cannot overlap GO.
    this.calibrationPhase = 'countdown';
    this.calibrationHomeWarning = '';
    this._updateCalibrationUi();
  },

  onWristPivotCaptureProcessing: function() {
    this._stopCalibrationCountdown();
    this.calibrationPhase = 'processing';
    this.calibrationExpectedResult = true;
    this.calibrationCaptureRemainingMs = 0;
    this._updateCalibrationUi();
  },

  onWristPivotCaptureProgress: function(event) {
    const detail = event?.detail || {};
    if (Number.isFinite(Number(detail.remainingMs))) {
      this.calibrationCaptureRemainingMs = Math.max(0, Number(detail.remainingMs));
      if (detail.stage === 'instruction') this.calibrationPhase = 'instruction';
      else if (detail.stage === 'capture') {
        this.calibrationPhase = 'capturing';
        // CAPTURE progress is emitted only after GO has been hidden.
      }
      this._updateCalibrationUi();
    }
  },

  onWristPivotHomeCaptured: function(event) {
    const detail = event?.detail || {};
    if (!this.calibrationOpen || detail.hand !== this.calibrationHand) return;
    this.calibrationHomeCaptured = true;
    this._removeCalibrationHomeGuide();
    const scene = document.querySelector('a-scene');
    if (!scene || !Array.isArray(detail.position) || detail.position.length !== 3
      || !Array.isArray(detail.rotation) || detail.rotation.length !== 4) return;
    const guide = document.createElement('a-box');
    guide.setAttribute('class', 'calibration-home-guide');
    guide.setAttribute('geometry', { primitive: 'box', width: 0.12, height: 0.22, depth: 0.07 });
    guide.setAttribute('material', { color: '#42A5F5', opacity: 0.20, transparent: true, wireframe: true, depthWrite: false });
    guide.setAttribute('position', detail.position.join(' '));
    scene.appendChild(guide);
    // The guide is a direct scene child and is never parented to the
    // controller, so its world-space pose remains fixed during gestures.
    if (guide.object3D?.quaternion?.set) {
      guide.object3D.quaternion.set(...detail.rotation);
    } else {
      guide.setAttribute('quaternion', detail.rotation.join(' '));
    }
    this.calibrationHomeGuide = guide;
    this._updateCalibrationUi();
  },

  onWristPivotHomeReadiness: function(event) {
    const detail = event?.detail || {};
    if (!this.calibrationOpen || detail.hand !== this.calibrationHand) return;
    this.calibrationHomeReady = detail.ready !== false;
    this.calibrationHomeWarning = this.calibrationHomeReady ? '' : 'MOVE BACK INTO THE BLUE BOX';
    this._updateCalibrationUi();
  },

  _removeCalibrationHomeGuide: function() {
    if (this.calibrationHomeGuide?.parentNode) this.calibrationHomeGuide.parentNode.removeChild(this.calibrationHomeGuide);
    this.calibrationHomeGuide = null;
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
    this.panel.setAttribute('opacity', '1');
    this.panel.setAttribute('transparent', 'false');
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
    this.panelTitleText = text('Teleoperation', 0, this.layout.top - 0.045, { width: width * 0.98 });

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
    // Pivot and Natural Arc are each their own full-width Control row so the
    // pivot label (including the unavailable-with-arc text) stays readable
    // in the headset.
    this.wristPivotCompensationButton = controlButton('Wrist Pivot: Off', 0, this.onWristPivotCompensationButtonAction, '#795548');
    this.naturalWristArcButton = controlButton('Natural Arc: Off', 0, this.onNaturalWristArcButtonAction, '#2E7D32');
    this.jointClampButton = controlButton('Joint: High', 0, this.onJointClampButtonAction, '#546E7A');
    this.endEffectorClampButton = controlButton('EE: High', 0, this.onEndEffectorClampButtonAction, '#37474F');
    this.jointCustomButton = controlButton('Joint Custom: 10 degrees', 0, this.onJointCustomButtonAction, '#607D8B');
    this.endEffectorCustomButton = controlButton('EE Custom: 100 mm', 0, this.onEndEffectorCustomButtonAction, '#607D8B');
    // B7 Phase D: full-width Control Scheme row (same style as the Pivot /
    // Natural Arc rows). It sits LAST so the established slots 0-7 and the
    // Custom packing cadence above are unchanged.
    this.controlSchemeButton = controlButton('Control Scheme: Standard', 0, this.onControlSchemeButtonAction, '#6A1B9A');
    // B7 Done-trap fix: a full-width Edit Mapping row, visible only while
    // the scheme is Custom. The Control Scheme row keeps cycling schemes;
    // this row only opens the mapping sub-panel.
    this.editMappingButton = controlButton('Edit Mapping', 0, this.onEditMappingAction, '#6A1B9A');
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
    this.wristPivotButton = generalButton('Wrist Pivot Calibration', -0.47, this.onWristPivotButtonAction, '#5E35B1');

    // Calibration modal. It uses the same VR-button primitives and replaces
    // the tab content while active, just like the existing numeric keypad.
    this.calibrationGroup = document.createElement('a-entity');
    this.calibrationGroup.setAttribute('visible', false);
    this.contentWrapper.appendChild(this.calibrationGroup);
    const calibrationText = (value, y, color = '#ffffff') => {
      const item = document.createElement('a-text');
      item.setAttribute('value', value);
      item.setAttribute('align', 'center');
      item.setAttribute('anchor', 'center');
      item.setAttribute('baseline', 'center');
      item.setAttribute('position', `0 ${y} 0.015`);
      item.setAttribute('width', this.layout.textWidth);
      item.setAttribute('color', color);
      this.calibrationGroup.appendChild(item);
      return item;
    };
    this.calibrationTitleText = calibrationText('Wrist Pivot Calibration', 0.30);
    this.calibrationTitleText.setAttribute('scale', '1.35 1.35 1.35');
    this.calibrationTitleText.setAttribute('width', width * 0.90);
    this.calibrationTitleText.setAttribute('wrap-count', '28');
    this.calibrationTitleText.setAttribute('font', 'roboto');
    this.calibrationInstructionText = calibrationText('', 0.19, '#ffffff');
    this.calibrationInstructionText.setAttribute('scale', '1.22 1.22 1.22');
    this.calibrationInstructionText.setAttribute('width', width * 0.90);
    this.calibrationInstructionText.setAttribute('wrap-count', '52');
    this.calibrationInstructionText.setAttribute('font', 'roboto');
    this.calibrationStatusText = calibrationText('', 0.09, '#FFFFFF');
    this.calibrationStatusText.setAttribute('scale', '1.18 1.18 1.18');
    this.calibrationStatusText.setAttribute('width', width * 0.90);
    this.calibrationStatusText.setAttribute('wrap-count', '46');
    this.calibrationStatusText.setAttribute('font', 'roboto');
    this.calibrationMetricText = calibrationText('', 0.01, '#E0F7FA');
    this.calibrationMetricText.setAttribute('scale', '1.05 1.05 1.05');
    this.calibrationMetricText.setAttribute('width', width * 0.90);
    this.calibrationMetricText.setAttribute('wrap-count', '46');
    this.calibrationMetricText.setAttribute('font', 'roboto');
    this.calibrationDetailText = calibrationText('', -0.255, '#CFD8DC');
    this.calibrationDetailText.setAttribute('scale', '0.98 0.98 0.98');
    this.calibrationDetailText.setAttribute('width', width * 0.90);
    this.calibrationDetailText.setAttribute('wrap-count', '46');
    this.calibrationDetailText.setAttribute('font', 'roboto');
    // Large dependency-free geometric cross.  It replaces the old tiny ASCII
    // glyph and stays in the same panel coordinate space as the instructions.
    this.calibrationCrossGroup = document.createElement('a-entity');
    this.calibrationCrossGroup.setAttribute('class', 'calibration-cross-guide');
    // Dedicated lower band: the cross never shares a baseline with the
    // instruction/metric text above or the calibration controls below.
    this.calibrationCrossGroup.setAttribute('position', '0 -0.12 0.018');
    const crossPart = (tag, geometry, color = '#FFFFFF') => {
      const part = document.createElement(tag);
      part.setAttribute('class', 'calibration-cross-guide-part');
      part.setAttribute('geometry', geometry);
      part.setAttribute('material', { color, opacity: 1, transparent: false });
      this.calibrationCrossGroup.appendChild(part);
      return part;
    };
    this.calibrationCrossHorizontal = crossPart('a-box', { primitive: 'box', width: 0.36, height: 0.014, depth: 0.012 }, '#FFFFFF');
    this.calibrationCrossVertical = crossPart('a-box', { primitive: 'box', width: 0.014, height: 0.19, depth: 0.012 }, '#FFFFFF');
    this.calibrationCrossCenter = crossPart('a-sphere', { primitive: 'sphere', radius: 0.030 }, '#00E5FF');
    this.calibrationCrossCenter.setAttribute('position', '0 0 0.008');
    this.calibrationGroup.appendChild(this.calibrationCrossGroup);
    this.calibrationHomeWarningText = calibrationText('', -0.245, '#FF5252');
    this.calibrationHomeWarningText.setAttribute('class', 'calibration-home-warning');
    this.calibrationHomeWarningText.setAttribute('scale', '1.25 1.25 1.25');
    this.calibrationHomeWarningText.setAttribute('width', width * 0.88);
    this.calibrationHomeWarningText.setAttribute('wrap-count', '30');
    this.calibrationHomeWarningText.setAttribute('font', 'roboto');
    setTimeout(() => this.calibrationHomeWarningText?.setAttribute('visible', false), 0);
    this.calibrationCountdownText = calibrationText('', 0.04, '#FFD54F');
    // Keep every countdown glyph on the same true panel-center anchor. The
    // moderate scale remains prominent without dominating the modal.
    this.calibrationCountdownText.setAttribute('position', '0 0.04 0.022');
    this.calibrationCountdownText.setAttribute('align', 'center');
    this.calibrationCountdownText.setAttribute('anchor', 'center');
    this.calibrationCountdownText.setAttribute('baseline', 'center');
    this.calibrationCountdownText.setAttribute('scale', '2.4 2.4 2.4');
    this.calibrationCountdownText.setAttribute('width', width * 0.76);
    this.calibrationCountdownText.setAttribute('wrap-count', '6');
    this.calibrationCountdownText.setAttribute('font', 'roboto');
    this.calibrationProgressTrack = document.createElement('a-box');
    this.calibrationProgressTrack.setAttribute('position', '0 -0.18 0.015');
    this.calibrationProgressTrack.setAttribute('width', width * 0.72);
    this.calibrationProgressTrack.setAttribute('height', '0.035');
    this.calibrationProgressTrack.setAttribute('depth', '0.008');
    this.calibrationProgressTrack.setAttribute('color', '#37474F');
    this.calibrationGroup.appendChild(this.calibrationProgressTrack);
    this.calibrationProgressFill = document.createElement('a-box');
    this.calibrationProgressFill.setAttribute('position', `${-width * 0.36} -0.18 0.022`);
    this.calibrationProgressFill.setAttribute('width', '0');
    this.calibrationProgressFill.setAttribute('height', '0.035');
    this.calibrationProgressFill.setAttribute('depth', '0.010');
    this.calibrationProgressFill.setAttribute('color', '#66BB6A');
    this.calibrationGroup.appendChild(this.calibrationProgressFill);
    const calibrationButton = (label, x, y, callback, color = '#455A64') => {
      const button = this._makeButton(label, x, y, callback, color, false, width * 0.37, width * 0.34, 14);
      this.calibrationGroup.appendChild(button);
      return button;
    };
    this.calibrationHandButton = calibrationButton('Hand: Right', -width * 0.20, -0.35, this.onCalibrationHandAction, '#3949AB');
    this.calibrationStartButton = calibrationButton('Start', width * 0.20, -0.35, this.onCalibrationStartAction, '#4CAF50');
    this.calibrationReadyButton = calibrationButton('READY', 0, -0.35, this.onCalibrationReadyAction, '#4CAF50');
    this.calibrationSaveButton = calibrationButton('Save', -width * 0.20, -0.35, this.onCalibrationSaveAction, '#2196F3');
    this.calibrationRetryButton = calibrationButton('Retry', width * 0.20, -0.35, this.onCalibrationRetryAction, '#FF9800');
    this.calibrationClearButton = calibrationButton('Clear Calibration', -width * 0.20, -0.45, this.onCalibrationClearAction, '#795548');
    this.calibrationCancelButton = calibrationButton('Cancel', width * 0.20, -0.45, this.onCalibrationCancelAction, '#f44336');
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
      this.gripSpeedButton, this.wristPivotCompensationButton,
      this.naturalWristArcButton,
      this.jointClampButton, this.endEffectorClampButton,
      this.jointCustomButton, this.endEffectorCustomButton,
      this.controlSchemeButton, this.editMappingButton
    ];
    this.generalRows = [
      this.connectButton, this.cameraVisibilityButton, this.terminalVisibilityButton,
      this.cameraRefreshButton, this.lockButton, this.resetButton, this.wristPivotButton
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
    // B7 Phase D: dedicated Controller Mapping sub-panel for the Custom
    // scheme. Same modal mechanics as the keypad: created ONCE and reused,
    // full-width one-row-per-input buttons (comfortable raycast targets at
    // the existing row height), a short status line, and a Done button. No
    // controller diagram or drag UI. Exact positions are assigned by the
    // mapping branch of _layoutContent; the fitted panel grows downward so
    // all 9 rows fit without paging.
    this.mappingGroup = document.createElement('a-entity');
    this.mappingGroup.setAttribute('visible', false);
    this.contentWrapper.appendChild(this.mappingGroup);
    const mappingText = (value, y, color = '#ffffff') => {
      const item = document.createElement('a-text');
      item.setAttribute('value', value);
      item.setAttribute('align', 'center');
      item.setAttribute('position', `0 ${y} 0.015`);
      item.setAttribute('width', this.layout.textWidth);
      item.setAttribute('color', color);
      this.mappingGroup.appendChild(item);
      return item;
    };
    this.mappingTitleText = mappingText('Controller Mapping', 0.12);
    this.mappingStatusText = mappingText('', -0.70, '#b0bec5');
    this.mappingRowButtons = [];
    this.mappingButtonByInput = {};
    this.mappingInputOrder.forEach((input) => {
      const label = `${this.mappingInputLabels[input]}: ${this._mappingActionLabel('none')}`;
      const button = this._makeButton(label, 0, 0, () => this.onMappingInputAction(input), '#455A64', false, this.layout.buttonWidth);
      this.mappingGroup.appendChild(button);
      this.mappingRowButtons.push(button);
      this.mappingButtonByInput[input] = button;
    });
    this.mappingDoneButton = this._makeButton('Done', 0, -0.78, this.onMappingDoneAction, '#4CAF50', false, this.layout.buttonWidth);
    this.mappingGroup.appendChild(this.mappingDoneButton);
    this.activeTab = 'general';
    this.updateControlControls();
    this._setActiveTab('general');
    // The ONLY live position read: post-attach, post-user-move grab-end
    // re-pins the component-owned pose (see onPanelGrabEnd). Fits never read.
    this.panel.addEventListener('grab-start', this.onPanelGrabStart);
    this.panel.addEventListener('grab-end', this.onPanelGrabEnd);
    this.el.appendChild(this.panel);
  },

  onPanelGrabStart: function() {
    // A trigger-drag of the panel must suppress a trigger-engage mapping
    // (the grabbable triggerdown never registers with the vr-button set).
    try {
      if (window.webSocketManager && typeof window.webSocketManager.beginUiGrabInteraction === 'function') {
        window.webSocketManager.beginUiGrabInteraction(this.panel);
      }
    } catch (_) { /* suppression is best-effort */ }
  },

  onPanelGrabEnd: function() {
    try {
      if (window.webSocketManager && typeof window.webSocketManager.endUiGrabInteraction === 'function') {
        window.webSocketManager.endUiGrabInteraction(this.panel);
      }
    } catch (_) { /* suppression is best-effort */ }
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
    this.wristPivotButton?.setAttribute('visible', this.activeTab === 'general');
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

  onWristPivotButtonAction: function() {
    this.calibrationOpen = true;
    if (typeof window.webSocketManager?.setWristPivotCalibrationActive === 'function') {
      window.webSocketManager.setWristPivotCalibrationActive(true);
    }
    this.calibrationPhase = 'intro';
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    this.calibrationExpectedResult = false;
    this.calibrationResult = null;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this._updateCalibrationUi();
  },

  onCalibrationHandAction: function() {
    if (this.calibrationPhase !== 'intro') return;
    this.calibrationHand = this.calibrationHand === 'right' ? 'left' : 'right';
    this.calibrationResult = null;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this.calibrationPhase = 'intro';
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    this._updateCalibrationUi();
  },

  onCalibrationStartAction: function() {
    if (!this.calibrationOpen || !window.webSocketManager?.isConnected) return;
    if (!['intro', 'result', 'error', 'saved', 'cleared'].includes(this.calibrationPhase)) return;
    // A failed capture releases the transport gate; re-arm it before the
    // retry preparation countdown so no live controller packet can slip
    // through while the user gets ready again.
    if (typeof window.webSocketManager.setWristPivotCalibrationActive === 'function') {
      window.webSocketManager.setWristPivotCalibrationActive(true);
    }
    this._stopCalibrationCountdown();
    this._removeCalibrationHomeGuide();
    this.calibrationHomeCaptured = false;
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    if (typeof window.webSocketManager.cancelWristPivotCapture === 'function') {
      window.webSocketManager.cancelWristPivotCapture();
    }
    this.calibrationResult = null;
    this.calibrationExpectedResult = false;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this.calibrationCapturePhase = 0;
    this.calibrationCaptureRemainingMs = 0;
    this.calibrationCountdownValue = 0;
    this.calibrationPhase = 'instruction';
    this._updateCalibrationUi();
    const started = typeof window.webSocketManager.beginWristPivotCapture === 'function'
      && window.webSocketManager.beginWristPivotCapture(this.calibrationHand);
    if (!started) this.onWristPivotCaptureFailed({ detail: { reason: 'WebSocket is not connected' } });
  },

  onCalibrationReadyAction: function() {
    if (!this.calibrationOpen || this.calibrationPhase !== 'instruction') return;
    // Kept as a harmless compatibility callback for older panel bundles. The
    // panel READY control is never a production transition: only the selected
    // controller's fresh A/X rising edge may enter countdown, after the
    // manager validates its current XRFrame HOME pose.
    this.calibrationHomeReady = false;
    this.calibrationHomeWarning = 'PRESS A/X ON THE SELECTED CONTROLLER';
    this._updateCalibrationUi();
  },

  onCalibrationSaveAction: function() {
    if (this.calibrationPhase !== 'result' || !this.calibrationResult?.valid) return;
    if (typeof window.webSocketManager?.saveWristPivotCalibration === 'function') {
      this.calibrationExpectedSave = true;
      window.webSocketManager.saveWristPivotCalibration(this.calibrationHand);
    }
  },

  onCalibrationRetryAction: function() {
    this.onCalibrationStartAction();
  },

  onCalibrationCancelAction: function() {
    this._stopCalibrationCountdown();
    this._removeCalibrationHomeGuide();
    this.calibrationHomeCaptured = false;
    this.calibrationHomeReady = true;
    this.calibrationHomeWarning = '';
    if (typeof window.webSocketManager?.cancelWristPivotCapture === 'function') {
      window.webSocketManager.cancelWristPivotCapture('user cancelled');
    }
    if (typeof window.webSocketManager?.setWristPivotCalibrationActive === 'function') {
      window.webSocketManager.setWristPivotCalibrationActive(false);
    }
    this.calibrationOpen = false;
    this.calibrationExpectedResult = false;
    this.calibrationExpectedSave = false;
    this.calibrationExpectedClear = false;
    this.calibrationPhase = 'idle';
    this.calibrationResult = null;
    this.calibrationCapturePhase = 0;
    this.calibrationCaptureRemainingMs = 0;
    this.updateControlControls();
  },

  onCalibrationClearAction: function() {
    if (!window.webSocketManager?.isConnected) return;
    if (typeof window.webSocketManager.clearWristPivotCalibration === 'function') {
      this.calibrationExpectedClear = true;
      window.webSocketManager.clearWristPivotCalibration(this.calibrationHand);
    }
  },

  _stopCalibrationCountdown: function() {
    if (this.calibrationCountdownTimer !== null) clearInterval(this.calibrationCountdownTimer);
    this.calibrationCountdownTimer = null;
    this.calibrationCountdownValue = 0;
  },

  _updateCalibrationUi: function() {
    if (!this.calibrationGroup) return;
    const handLabel = this.calibrationHand === 'right' ? 'Right' : 'Left';
    const result = this.calibrationResult;
    const phase = Math.max(1, Math.min(this.calibrationMotionCues.length, this.calibrationCapturePhase || 1));
    const cue = this.calibrationMotionCues[phase - 1];
    const activeCapture = ['set_home_wait', 'home_countdown', 'instruction', 'countdown', 'capturing', 'processing'].includes(this.calibrationPhase);
    const dedicatedCountdown = ['home_countdown', 'countdown'].includes(this.calibrationPhase);
    const setVisible = (entity, visible) => entity?.setAttribute('visible', !!visible);
    const offset = result?.valid ? (result.offset_m || []).map((v) => (Number(v) * 1000).toFixed(1)) : [];

    this.calibrationHandButton?.components['vr-button']?.setText(`Hand: ${handLabel}`);
    this.calibrationTitleText?.setAttribute('value', this.calibrationPhase === 'intro' ? 'Wrist Pivot Calibration' : (cue?.title || 'Wrist Pivot Calibration'));
    this.calibrationInstructionText?.setAttribute('value', '');
    this.calibrationStatusText?.setAttribute('value', '');
    this.calibrationMetricText?.setAttribute('value', '');
    this.calibrationDetailText?.setAttribute('value', '');
    this.calibrationCountdownText?.setAttribute('value', '');
    this.calibrationHomeWarningText?.setAttribute('value', '');
    setVisible(this.calibrationInstructionText, !dedicatedCountdown);
    setVisible(this.calibrationStatusText, !dedicatedCountdown);
    setVisible(this.calibrationMetricText, !dedicatedCountdown);
    setVisible(this.calibrationCountdownText, false);
    setVisible(this.calibrationDetailText, !dedicatedCountdown);
    setVisible(this.calibrationCrossGroup, ['intro', 'instruction'].includes(this.calibrationPhase) && !dedicatedCountdown);
    setVisible(this.calibrationHomeWarningText, false);
    setVisible(this.calibrationProgressTrack, false);
    setVisible(this.calibrationProgressFill, false);
    setVisible(this.calibrationHandButton, this.calibrationPhase === 'intro');
    setVisible(this.calibrationStartButton, ['intro'].includes(this.calibrationPhase));
    // READY is intentionally not a ray-click. The selected controller's
    // primary face button (A/X) advances each gesture after HOME.
    setVisible(this.calibrationReadyButton, false);
    setVisible(this.calibrationSaveButton, this.calibrationPhase === 'result' && !!result?.valid);
    setVisible(this.calibrationRetryButton, ['result', 'error', 'saved', 'cleared'].includes(this.calibrationPhase));
    // Keep cancellation available while waiting/capturing, but make the
    // dedicated countdown/GO state visually clean and non-interactive.
    setVisible(this.calibrationCancelButton, !dedicatedCountdown);
    setVisible(this.calibrationClearButton, false);

    if (this.calibrationPhase === 'intro') {
      this.calibrationTitleText?.setAttribute('value', 'WRIST CALIBRATION');
      this.calibrationInstructionText?.setAttribute('value', 'Keep your hand in roughly one place.');
      this.calibrationStatusText?.setAttribute('value', 'You will do 3 small movements:');
      this.calibrationMetricText?.setAttribute('value', 'TWIST   UP / DOWN   LEFT / RIGHT');
      this.calibrationDetailText?.setAttribute('value', 'The cross shows the three motions.');
    } else if (this.calibrationPhase === 'set_home_wait') {
      this.calibrationTitleText?.setAttribute('value', 'SET HOME');
      this.calibrationInstructionText?.setAttribute('value', 'Hold the controller in your normal teleop position.');
      this.calibrationStatusText?.setAttribute('value', `Press ${this.calibrationHand === 'right' ? 'A' : 'X'} when ready.`);
      this.calibrationMetricText?.setAttribute('value', 'The blue box will mark this position.');
      this.calibrationDetailText?.setAttribute('value', '');
    } else if (this.calibrationPhase === 'home_countdown') {
      this.calibrationTitleText?.setAttribute('value', 'SET HOME');
      this.calibrationInstructionText?.setAttribute('value', '');
      this.calibrationStatusText?.setAttribute('value', '');
      this.calibrationMetricText?.setAttribute('value', '');
      this.calibrationDetailText?.setAttribute('value', '');
      this.calibrationCountdownText?.setAttribute('value', String(this.calibrationCountdownValue || ''));
      setVisible(this.calibrationCountdownText, true);
    } else if (this.calibrationPhase === 'instruction') {
      this.calibrationTitleText?.setAttribute('value', `STEP ${phase} / ${this.calibrationCaptureTotalPhases}`);
      this.calibrationInstructionText?.setAttribute('value', 'Put the controller back in the blue HOME box.');
      this.calibrationStatusText?.setAttribute('value', this.calibrationHomeWarning || `PRESS ${this.calibrationHand === 'right' ? 'A' : 'X'} WHEN READY`);
      this.calibrationMetricText?.setAttribute('value', cue.title);
      this.calibrationDetailText?.setAttribute('value', `${cue.line1} ${cue.line2}`);
      if (this.calibrationHomeWarning) {
        this.calibrationHomeWarningText?.setAttribute('value', this.calibrationHomeWarning);
        setVisible(this.calibrationHomeWarningText, true);
        setVisible(this.calibrationStatusText, false);
        setVisible(this.calibrationDetailText, false);
        setVisible(this.calibrationCrossGroup, false);
      }
    } else if (this.calibrationPhase === 'countdown') {
      this.calibrationTitleText?.setAttribute('value', cue.title);
      this.calibrationInstructionText?.setAttribute('value', '');
      this.calibrationStatusText?.setAttribute('value', '');
      this.calibrationMetricText?.setAttribute('value', '');
      this.calibrationDetailText?.setAttribute('value', '');
      this.calibrationCountdownText?.setAttribute('value', String(this.calibrationCountdownValue || ''));
      setVisible(this.calibrationCountdownText, true);
    } else if (this.calibrationPhase === 'capturing') {
      const fraction = Math.max(0, Math.min(1, 1 - this.calibrationCaptureRemainingMs / 5000));
      const barWidth = this.data.width * 0.72 * fraction;
      this.calibrationInstructionText?.setAttribute('value', 'MOVE NOW');
      this.calibrationStatusText?.setAttribute('value', cue.capture);
      this.calibrationMetricText?.setAttribute('value', 'Stay close to HOME.');
      this.calibrationDetailText?.setAttribute('value', `${Math.ceil(this.calibrationCaptureRemainingMs / 1000)} seconds`);
      setVisible(this.calibrationCountdownText, false);
      setVisible(this.calibrationProgressTrack, true);
      setVisible(this.calibrationProgressFill, true);
      this.calibrationProgressFill?.setAttribute('width', Math.max(0.001, barWidth));
      this.calibrationProgressFill?.setAttribute('position', `${-this.data.width * 0.36 + barWidth / 2} -0.18 0.022`);
    } else if (this.calibrationPhase === 'processing') {
      this.calibrationInstructionText?.setAttribute('value', 'CALCULATING...');
    } else if (this.calibrationPhase === 'result' && result?.valid) {
      this.calibrationTitleText?.setAttribute('value', 'CALIBRATION COMPLETE');
      this.calibrationInstructionText?.setAttribute('value', `Offset  X: ${offset[0] || '--'} mm   Y: ${offset[1] || '--'} mm   Z: ${offset[2] || '--'} mm`);
      this.calibrationStatusText?.setAttribute('value', `RMS error: ${(Number(result.residual_rms_m) * 1000).toFixed(1)} mm`);
      this.calibrationMetricText?.setAttribute('value', `Max error: ${(Number(result.residual_max_m) * 1000).toFixed(1)} mm`);
      this.calibrationDetailText?.setAttribute('value', `Samples: ${result.sample_count ?? '--'}`);
    } else if (this.calibrationPhase === 'error') {
      this.calibrationTitleText?.setAttribute('value', 'CALIBRATION FAILED');
      this.calibrationInstructionText?.setAttribute('value', result?.reason || 'Invalid capture');
    } else if (this.calibrationPhase === 'saved') {
      this.calibrationTitleText?.setAttribute('value', 'CALIBRATION SAVED');
      this.calibrationInstructionText?.setAttribute('value', `Saved for ${handLabel}`);
    }
    this.setButtonDisabled(this.calibrationHandButton, this.calibrationPhase !== 'intro');
    this.setButtonDisabled(this.calibrationStartButton, !window.webSocketManager?.isConnected);
    this.setButtonDisabled(this.calibrationReadyButton, !window.webSocketManager?.isConnected);
    this.setButtonDisabled(this.calibrationSaveButton, this.calibrationPhase !== 'result' || !result?.valid);
    this.setButtonDisabled(this.calibrationRetryButton, !['result', 'error', 'saved', 'cleared'].includes(this.calibrationPhase));
    this.setButtonDisabled(this.calibrationCancelButton, false);
    this._layoutContent();
    this._syncInteractiveTargets();
  },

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
    // Keep the compact baseline deterministic across JS floating-point
    // subtraction (the dashboard relies on the exact 0.84 footprint).
    const panelHeight = Math.round(Math.max(0.84, this.layout.top - bottom) * 1e6) / 1e6;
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
    if (this.calibrationOpen && this.calibrationGroup) {
      this.panelTitleText?.setAttribute('visible', false);
      this.statusIndicator?.setAttribute('visible', false);
      this.statusText?.setAttribute('visible', false);
      this.tabControlButton?.setAttribute('visible', false);
      this.tabGeneralButton?.setAttribute('visible', false);
      this.tabRecordingButton?.setAttribute('visible', false);
      this.controlGroup?.setAttribute('visible', false);
      this.generalGroup?.setAttribute('visible', false);
      this.recordingGroup?.setAttribute('visible', false);
      this.wristPivotButton?.setAttribute('visible', false);
      this.keypadGroup?.setAttribute('visible', false);
      this.mappingGroup?.setAttribute('visible', false);
      this.calibrationGroup.setAttribute('visible', true);
      const bottom = -0.45 - this.layout.buttonHeight - this.layout.bottomPadding;
      this._fitPanelToContent(bottom);
      return;
    }
    if (this.keypadOpen && this.keypadGroup) {
      // The keypad modal replaces every tab's content without reserving
      // space for the hidden Custom rows underneath. The active tab is left
      // untouched so closing restores the exact previous geometry.
      this.controlGroup?.setAttribute('visible', false);
      this.generalGroup?.setAttribute('visible', false);
      this.recordingGroup?.setAttribute('visible', false);
      this.wristPivotButton?.setAttribute('visible', false);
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
    if (this.mappingOpen && this.mappingGroup) {
      // The Controller Mapping modal replaces every tab's content without
      // reserving space for the hidden Control rows underneath. The active
      // tab is left untouched so Done restores the exact previous geometry.
      // All 9 input rows use the existing full-width row height at the
      // standard rowStep cadence, so every target stays comfortable with no
      // paging: the fitted panel simply grows downward (title 0.12, rows
      // from 0.02, status one step below the last row, Done at -0.78).
      this.controlGroup?.setAttribute('visible', false);
      this.generalGroup?.setAttribute('visible', false);
      this.recordingGroup?.setAttribute('visible', false);
      this.wristPivotButton?.setAttribute('visible', false);
      this.customHelpLine1?.setAttribute('visible', false);
      this.customHelpLine2?.setAttribute('visible', false);
      this.customHelpLine3?.setAttribute('visible', false);
      this.keypadGroup?.setAttribute('visible', false);
      this.calibrationGroup?.setAttribute('visible', false);
      this.mappingGroup.setAttribute('visible', true);
      if (this.mappingTitleText) this.mappingTitleText.setAttribute('position', '0 0.12 0.015');
      const mappingRowStartY = 0.02;
      (this.mappingRowButtons || []).forEach((button, index) => {
        button.setAttribute('position', `0 ${mappingRowStartY - index * this.layout.rowStep} 0.015`);
      });
      const mappingRowCount = Math.max(1, (this.mappingRowButtons || []).length);
      const lastMappingRowY = mappingRowStartY - (mappingRowCount - 1) * this.layout.rowStep;
      if (this.mappingStatusText) {
        this.mappingStatusText.setAttribute('position', `0 ${lastMappingRowY - 0.08} 0.015`);
      }
      if (this.mappingDoneButton) this.mappingDoneButton.setAttribute('position', '0 -0.78 0.015');
      const bottom = -0.78 - this.layout.buttonHeight / 2 - this.layout.bottomPadding;
      // Same top-edge-anchored fit as the tab paths.
      this._fitPanelToContent(bottom);
      return;
    }
    this.keypadGroup?.setAttribute('visible', false);
    this.mappingGroup?.setAttribute('visible', false);
    this.calibrationGroup?.setAttribute('visible', false);
    this.panelTitleText?.setAttribute('visible', true);
    this.statusIndicator?.setAttribute('visible', true);
    this.statusText?.setAttribute('visible', true);
    this.tabControlButton?.setAttribute('visible', true);
    this.tabGeneralButton?.setAttribute('visible', true);
    this.tabRecordingButton?.setAttribute('visible', true);
    // Restore tab-group visibility without switching tabs (keypad close path).
    if (['control', 'general', 'recording'].includes(this.activeTab)) {
      this.controlGroup?.setAttribute('visible', this.activeTab === 'control');
      this.generalGroup?.setAttribute('visible', this.activeTab === 'general');
      this.recordingGroup?.setAttribute('visible', this.activeTab === 'recording');
      this.wristPivotButton?.setAttribute('visible', this.activeTab === 'general');
    }
    // B7 requirement 13: the Trigger / Grip Speed rows drop out of the
    // layout (not just the raycast set) while the effective mapping has no
    // use for them. The Control Scheme row itself is always visible; the
    // Edit Mapping row joins the layout only while the scheme is Custom
    // (Standard/Alternative geometry is unchanged).
    const controlVisible = [
      this.scaleButton,
      this.triggerRowVisible ? this.triggerModeButton : null,
      this.smoothingButton,
      this.gripSpeedRowVisible ? this.gripSpeedButton : null,
      this.wristPivotCompensationButton,
      this.naturalWristArcButton,
      this.jointClampButton, this.endEffectorClampButton,
      this.jointClampMode === 'Custom' ? this.jointCustomButton : null,
      this.endEffectorClampMode === 'Custom' ? this.endEffectorCustomButton : null,
      this.controlSchemeButton,
      this.controlScheme === 'Custom' ? this.editMappingButton : null
    ].filter(Boolean);
    this.wristPivotCompensationButton?.setAttribute('visible', this.activeTab === 'control');
    this.naturalWristArcButton?.setAttribute('visible', this.activeTab === 'control');
    // Pivot and Natural Arc each own a full-width vertical row now.
    const rows = this.activeTab === 'general' ? this.generalRows
      : (this.activeTab === 'recording' ? this.recordingRows : controlVisible);
    // Recording keeps a little more breathing room for its status line while
    // retaining the same compact fitted height calculation.
    const rowOrigin = this.activeTab === 'recording'
      ? this.layout.firstRowY - 0.020
      : this.layout.firstRowY;
    const rowStep = this.activeTab === 'general'
      ? 0.068
      : (this.activeTab === 'control' ? 0.070 : this.layout.rowStep);
    // Pivot and Natural Arc each take one full-width row at the compact
    // control cadence (indices 0-7). The Control Scheme row owns index 8+
    // and optional Custom rows pack after it. Preserve the established 0.080
    // spacing between index-8+ rows so keypad and hit-testing geometry for
    // those rows remain unchanged.
    const rowY = (index) => {
      if (this.activeTab !== 'control' || index < 8) return rowOrigin - index * rowStep;
      return rowOrigin - 7 * rowStep - (index - 7) * 0.080;
    };
    rows.forEach((button, index) => {
      button.setAttribute('position', `0 ${rowY(index)} 0.015`);
    });
    const lastY = rows.length ? rowY(rows.length - 1) : this.layout.firstRowY;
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
      // The compact pivot row uses the reclaimed seat immediately above the
      // help block; move the shared block up with it so its final glyph keeps
      // the established 0.02 m lower margin.
      let helpY = lastY - (this.activeTab === 'control' ? 0.035 : 0.055);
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
    // While a mapping send is pending, the scheme row, the Edit row, and
    // the mapping rows stay non-targets (their disabled bit is set by the
    // pending begin/end helpers); Done keeps working so the modal can close.
    //
    // Diff-based apply (via _applyInteractivePlan at each exit): only
    // membership CHANGES touch the buttons. A blind deactivate-then-
    // reactivate pass would directly tear down an in-progress press
    // (vr-button onMouseLeave clears isPressed and ends the UI
    // interaction) that the re-activation cannot restore, so a background
    // refresh landing mid-hold (e.g. the 1 Hz dataset poll ->
    // onDatasetState -> refreshRecordingUi) would silently cancel mapping-
    // row and Done presses. Leaving the set still gets the full teardown.
    const mappingSendPending = !!this.controlMappingPending;
    const plan = new Map();
    const set = (button, active) => { if (button) plan.set(button, !!active); };
    const applyPlan = () => this._applyInteractivePlan(plan);
    if (this.calibrationOpen) {
      (this.controlRows || []).forEach((button) => set(button, false));
      (this.generalRows || []).forEach((button) => set(button, false));
      set(this.wristPivotButton, false);
      (this.recordingRows || []).forEach((button) => set(button, false));
      set(this.tabControlButton, false);
      set(this.tabGeneralButton, false);
      set(this.tabRecordingButton, false);
      [this.calibrationHandButton, this.calibrationStartButton, this.calibrationReadyButton,
        this.calibrationSaveButton, this.calibrationRetryButton, this.calibrationClearButton, this.calibrationCancelButton]
        .forEach((button) => {
          const component = button?.components && button.components['vr-button'];
          const visible = button?.getAttribute('visible') !== false && button?.getAttribute('visible') !== 'false';
          set(button, visible && !(component && component.data && component.data.disabled));
        });
      this._refreshRaycasters();
      applyPlan();
      return;
    }
    // Explicitly clear every wizard target on exit.  Hidden A-Frame entities
    // can otherwise retain a stale clickable class until the next modal open.
    [this.calibrationHandButton, this.calibrationStartButton, this.calibrationReadyButton,
      this.calibrationSaveButton, this.calibrationRetryButton, this.calibrationClearButton,
      this.calibrationCancelButton].forEach((button) => set(button, false));
    (this.mappingRowButtons || []).forEach((button) => set(button, false));
    set(this.mappingDoneButton, false);
    if (this.keypadOpen) {
      // Modal exclusivity: every panel button outside the modal loses its
      // raycast class (with the existing stale-hover/press clearing) and
      // only the modal keys stay targets. Other panels' components are
      // untouched.
      (this.controlRows || []).forEach((button) => set(button, false));
      (this.generalRows || []).forEach((button) => set(button, false));
      (this.recordingRows || []).forEach((button) => set(button, false));
      set(this.tabControlButton, false);
      set(this.tabGeneralButton, false);
      set(this.tabRecordingButton, false);
      (this.keypadButtons || []).forEach((button) => set(button, true));
      this._refreshRaycasters();
      applyPlan();
      return;
    }
    if (this.mappingOpen) {
      // Same modal exclusivity as the keypad: only the 9 mapping rows and
      // Done stay raycast targets while the sub-panel is open.
      (this.controlRows || []).forEach((button) => set(button, false));
      (this.generalRows || []).forEach((button) => set(button, false));
      set(this.wristPivotButton, false);
      (this.recordingRows || []).forEach((button) => set(button, false));
      set(this.tabControlButton, false);
      set(this.tabGeneralButton, false);
      set(this.tabRecordingButton, false);
      (this.keypadButtons || []).forEach((button) => set(button, false));
      // A pending mapping send freezes the mapping rows (Done still closes).
      (this.mappingRowButtons || []).forEach((button) => set(button, !mappingSendPending));
      set(this.mappingDoneButton, true);
      this._refreshRaycasters();
      applyPlan();
      return;
    }
    const controlActive = this.activeTab === 'control';
    const generalActive = this.activeTab === 'general';
    const recordingActive = this.activeTab === 'recording';
    (this.controlRows || []).forEach((button) => {
      // Custom rows and the requirement-13 contextual rows (Trigger, Grip
      // Speed, Edit Mapping) are raycastable only while visible; every other
      // Control row is always visible on its tab.
      const visibilityGated = button === this.jointCustomButton || button === this.endEffectorCustomButton
        || button === this.triggerModeButton || button === this.gripSpeedButton
        || button === this.editMappingButton;
      const customVisible = !visibilityGated
        || (button.getAttribute('visible') !== false && button.getAttribute('visible') !== 'false');
      // A disabled row (e.g. the pivot row while Natural Arc excludes it) is
      // never raycastable, mirroring the general/recording loops below, so a
      // tab round-trip cannot re-arm it.
      const component = button.components && button.components['vr-button'];
      set(button, controlActive && customVisible && !(component && component.data && component.data.disabled));
    });
    (this.generalRows || []).forEach((button) => {
      const component = button.components && button.components['vr-button'];
      set(button, generalActive && !(component && component.data && component.data.disabled));
    });
    set(this.wristPivotButton, generalActive);
    (this.recordingRows || []).forEach((button) => {
      const component = button.components && button.components['vr-button'];
      set(button, recordingActive && !(component && component.data && component.data.disabled));
    });
    // The tab strip stays reachable in normal mode (it must be re-armed
    // after modal exclusivity removed it), while the hidden keypad keys and
    // mapping controls are never raycast targets outside their modals.
    set(this.tabControlButton, true);
    set(this.tabGeneralButton, true);
    set(this.tabRecordingButton, true);
    (this.keypadButtons || []).forEach((button) => set(button, false));
    (this.mappingRowButtons || []).forEach((button) => set(button, false));
    set(this.mappingDoneButton, false);
    this._refreshRaycasters();
    applyPlan();
  },

  _applyInteractivePlan: function(plan) {
    // Diff-based apply for _syncInteractiveTargets: only membership CHANGES
    // touch the buttons. End states are identical to a blind pass, but an
    // already-active button is never deactivated-then-reactivated, so an
    // in-progress press survives background refreshes. Leaving the set
    // still gets the full _setButtonInteractive teardown (stale hover/press
    // clearing is preserved exactly where membership really changes).
    if (!plan || typeof plan.forEach !== 'function') return;
    plan.forEach((active, button) => {
      if (!button || !button.classList) return;
      if (button.classList.contains('clickable') === active) return;
      this._setButtonInteractive(button, active);
    });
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
    // Canonical exclusion: while Natural Arc is On the pivot control is
    // visibly disabled (grey #888888 via setButtonDisabled) with an explicit
    // unavailable label. The calibration suffix is kept when Arc is Off and
    // pivot is On.
    const arcExcluding = this.naturalWristArc === 'On';
    const pivotMode = this._normalizeWristPivotMode(this.wristPivotCompensation);
    if (arcExcluding) {
      setText(
        this.wristPivotCompensationButton,
        'Wrist Pivot: Off (Unavailable with Natural Wrist Arc)'
      );
    } else {
      setText(
        this.wristPivotCompensationButton,
        `Wrist Pivot: ${pivotMode}${pivotMode !== 'Off' ? this._wristPivotCalibrationSuffix() : ''}`
      );
    }
    this.setButtonDisabled(this.wristPivotCompensationButton, arcExcluding);
    setText(this.naturalWristArcButton, `Natural Arc: ${this.naturalWristArc}`);
    setText(this.jointClampButton, `Joint: ${this.jointClampMode}`);
    setText(this.endEffectorClampButton, `EE: ${this.endEffectorClampMode}`);
    setText(this.jointCustomButton, `Joint Custom: ${this.jointCustomDeg} ${Number(this.jointCustomDeg) === 1 ? 'degree' : 'degrees'}`);
    setText(this.endEffectorCustomButton, `EE Custom: ${this.endEffectorCustomMm} mm`);
    this.jointCustomButton?.setAttribute('visible', this.jointClampMode === 'Custom');
    this.endEffectorCustomButton?.setAttribute('visible', this.endEffectorClampMode === 'Custom');
    setText(this.controlSchemeButton, `Control Scheme: ${this.controlScheme}`);
    // The Edit Mapping row is a Custom-only companion to the scheme row: it
    // never changes the scheme itself, it only opens the mapping sub-panel.
    setText(this.editMappingButton, 'Edit Mapping');
    this.editMappingButton?.setAttribute('visible', this.controlScheme === 'Custom');
    // B7 requirement 13: contextual Control rows from the resolver's
    // EFFECTIVE mapping (Standard fallback included). A hidden row keeps its
    // stored value and keeps sending normally; only visibility (layout here,
    // raycast in _syncInteractiveTargets) changes.
    {
      const effective = this._effectiveControlBindings() || {};
      let hasAnalog = false;
      let hasGripperMotion = false;
      for (const key of Object.keys(effective)) {
        if (effective[key] === 'gripper_analog') hasAnalog = true;
        if (effective[key] === 'gripper_analog' || effective[key] === 'gripper_open'
          || effective[key] === 'gripper_close') hasGripperMotion = true;
      }
      this.triggerRowVisible = hasAnalog;
      this.gripSpeedRowVisible = hasGripperMotion;
      this.triggerModeButton?.setAttribute('visible', hasAnalog);
      this.gripSpeedButton?.setAttribute('visible', hasGripperMotion);
    }
    this._updateMappingUi();
    this._layoutContent();
    this._syncInteractiveTargets();
    if (arcExcluding) {
      // _syncInteractiveTargets keeps every visible Control row raycastable;
      // the excluded pivot row must additionally lose clickability here so a
      // disabled-but-visible button can never fire. Modal exclusivity is
      // untouched: calibration/keypad paths already clear all Control rows.
      this._setButtonInteractive(this.wristPivotCompensationButton, false);
      this._refreshRaycasters();
    }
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

  sendCurrentRuntimeSettings: function(mappingOverride) {
    if (!window.webSocketManager) {
      console.warn('⚠️ WebSocket manager not available');
      return;
    }

    if (!window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; runtime settings not sent');
      return;
    }

    // Once authoritative state has arrived, include the displayed clamp
    // tuple with every update. Before hydration, keep the packet partial so
    // default UI values cannot overwrite persisted clamps; the backend/CLI
    // preserves omitted clamp fields during that startup race.
    const clamps = (this.clampSettingsDirty || this.runtimeSettingsHydrated) ? {
      joint_movement_clamp: this.jointClampMode,
      joint_movement_clamp_custom_deg: this.jointCustomDeg,
      end_effector_movement_clamp: this.endEffectorClampMode,
      end_effector_movement_clamp_custom_mm: this.endEffectorCustomMm
    } : {};
    // B7 Phase D: the controller-mapping fields ride the same partial-packet
    // rule — included only after mapping hydration or an explicit user change
    // this session, so a pre-hydration send can never clobber a stored Custom
    // map with defaults. The manager omits undefined trailing fields, so the
    // packet shape is unchanged until the gate opens. A mappingOverride
    // carries a staged (not yet authoritative) change without mutating the
    // displayed values.
    const mapping = mappingOverride ? {
      scheme: mappingOverride.scheme,
      bindings: (mappingOverride.bindings && typeof mappingOverride.bindings === 'object'
        && !Array.isArray(mappingOverride.bindings)) ? { ...mappingOverride.bindings } : undefined
    } : ((this.controlSettingsDirty || this.controlSettingsHydrated) ? {
      scheme: this.controlScheme,
      bindings: (this.controlBindings && typeof this.controlBindings === 'object'
        && !Array.isArray(this.controlBindings)) ? { ...this.controlBindings } : undefined
    } : { scheme: undefined, bindings: undefined });
    window.webSocketManager.sendRuntimeSettings(
      this.workspaceScale,
      this.gripperTriggerMode,
      this.motionSmoothing,
      this.gripperSpeedMode,
      clamps,
      this.wristPivotCompensation,
      this.naturalWristArc,
      mapping.scheme,
      mapping.bindings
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
        '2:1 (Delicate)': ['Workspace Scale: 2:1', '#303F9F']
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
        'Very Smooth': '#AD1457'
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

  // B7 Phase D helpers. The TelerobotBindings global (bindings.js) owns the
  // presets, the compatibility table, and validation; this panel only reads
  // them. When bindings.js is not loaded (older harnesses), the Standard
  // equivalent below keeps the Control tab fully functional.
  _bindingsLib: function() {
    if (typeof TelerobotBindings !== 'undefined' && TelerobotBindings) return TelerobotBindings;
    if (typeof window !== 'undefined' && window && window.TelerobotBindings) return window.TelerobotBindings;
    return null;
  },

  _standardMappingFallback: function() {
    const lib = this._bindingsLib();
    if (lib && typeof lib.standardBindings === 'function') {
      try {
        return lib.standardBindings();
      } catch (_) { /* fall through to the literal below */ }
    }
    return {
      grip: 'engage', trigger: 'gripper_analog',
      face_primary: 'none', face_secondary: 'none',
      thumbstick_x: 'wrist_roll_analog', thumbstick_left: 'none',
      thumbstick_right: 'none', thumbstick_up: 'none', thumbstick_down: 'none'
    };
  },

  _effectiveControlBindings: function() {
    const lib = this._bindingsLib();
    if (lib && typeof lib.resolveEffectiveConfig === 'function') {
      try {
        return lib.resolveEffectiveConfig(this.controlScheme, this.controlBindings).bindings;
      } catch (_) { /* fall through to the Standard equivalent */ }
    }
    return this._standardMappingFallback();
  },

  _mappingResolverResult: function(bindings) {
    const lib = this._bindingsLib();
    if (lib && typeof lib.resolveEffectiveConfig === 'function') {
      try {
        return lib.resolveEffectiveConfig('Custom', bindings);
      } catch (_) { /* fall through to the fallback result */ }
    }
    return { scheme: 'Standard', bindings: this._standardMappingFallback(), fallback: true, errors: [] };
  },

  _mappingDraftBindings: function() {
    if (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings)) {
      return this.controlBindings;
    }
    return this._standardMappingFallback();
  },

  // Compatible actions in the table's own order (None included). Never
  // hard-coded here: the list comes straight from COMPATIBILITY.
  _compatibleActionsFor: function(input) {
    const lib = this._bindingsLib();
    if (lib && lib.COMPATIBILITY && Array.isArray(lib.COMPATIBILITY[input])
      && lib.COMPATIBILITY[input].length) {
      return lib.COMPATIBILITY[input].slice();
    }
    return ['none'];
  },

  _mappingActionLabel: function(action) {
    if (this.mappingActionLabels && this.mappingActionLabels[action] !== undefined) {
      return this.mappingActionLabels[action];
    }
    return String(action);
  },

  // Authoritative-display helpers: the displayed scheme/bindings are only
  // ever written from state/ack. Taps stage a change, send it, and park it
  // in controlMappingPending (disabling the scheme row, the Edit row, and
  // the mapping rows) until the matching authoritative broadcast arrives.
  _mappingPendingTargets: function() {
    return [this.controlSchemeButton, this.editMappingButton,
      ...((this.mappingRowButtons || []))];
  },

  _beginMappingPending: function(staged, origin) {
    this._clearMappingPendingTimer();
    this.controlSettingsDirty = true;
    // A new staged send supersedes any previous "not confirmed" warning.
    this.controlMappingUnconfirmed = false;
    this.controlMappingPending = {
      scheme: staged.scheme,
      bindings: (staged.bindings && typeof staged.bindings === 'object'
        && !Array.isArray(staged.bindings)) ? { ...staged.bindings } : undefined,
      origin,
      timer: null,
    };
    // Freeze the rows now; the displayed values stay authoritative until
    // state/ack arrives (rejection restore is then just re-enabling).
    for (const button of this._mappingPendingTargets()) this.setButtonDisabled(button, true);
    this._syncInteractiveTargets();
    const ms = (typeof this.controlMappingPendingMs === 'number')
      ? this.controlMappingPendingMs : 2000;
    this.controlMappingPending.timer = setTimeout(() => {
      // Bounded watchdog: never leave the rows permanently disabled. The
      // display was never mutated, so recovery is just re-enabling — but say
      // so explicitly instead of silently recovering: the staged change may
      // never have applied, so the user must verify the displayed values.
      this._pendingOpenMappingOnCustom = false;
      this.controlMappingUnconfirmed = true;
      this._endMappingPending();
    }, ms);
  },

  _displayedMappingMatchesStaged: function() {
    // True when the authoritative display equals the staged send: the scheme
    // matches and — when the staged send carried bindings — every staged
    // entry matches the displayed draft. A scheme-only staged send (no
    // stored bindings) is confirmed by the scheme alone.
    const staged = this.controlMappingPending;
    if (!staged) return false;
    if (staged.scheme !== undefined && this.controlScheme !== staged.scheme) return false;
    if (staged.bindings === undefined) return true;
    const current = (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings)) ? this.controlBindings : undefined;
    if (!current) return false;
    const keys = {};
    for (const key of Object.keys(staged.bindings)) keys[key] = true;
    for (const key of Object.keys(current)) keys[key] = true;
    for (const key of Object.keys(keys)) {
      if (staged.bindings[key] !== current[key]) return false;
    }
    return true;
  },

  _endMappingPending: function() {
    this._clearMappingPendingTimer();
    this.controlMappingPending = null;
    for (const button of this._mappingPendingTargets()) this.setButtonDisabled(button, false);
    this.updateControlControls();
  },

  _clearMappingPendingTimer: function() {
    if (this.controlMappingPending && this.controlMappingPending.timer) {
      clearTimeout(this.controlMappingPending.timer);
      this.controlMappingPending.timer = null;
    }
  },

  _clearMappingPending: function() {
    // Connection-change / remove() path: drop the in-flight send without
    // touching the authoritative display.
    this._pendingOpenMappingOnCustom = false;
    if (!this.controlMappingPending) return;
    this._endMappingPending();
  },

  onControlSchemeButtonAction: function(event) {
    // While a mapping send is pending, ignore rapid taps so they can never
    // queue divergent drafts.
    if (this.controlMappingPending) return;
    const order = ['Standard', 'Alternative', 'Custom'];
    const current = order.indexOf(this.controlScheme) !== -1 ? this.controlScheme : 'Standard';
    const next = order[(order.indexOf(current) + 1) % order.length];
    const previousEffective = this._effectiveControlBindings();
    let stagedBindings;
    if (next === 'Custom') {
      const stored = (this.controlBindings && typeof this.controlBindings === 'object'
        && !Array.isArray(this.controlBindings)) ? this.controlBindings : null;
      // Seed a fresh Custom draft from the previously effective mapping, so
      // Standard -> Custom starts from Standard (Alternative -> Custom from
      // Alternative). A stored draft — valid or invalid — is never
      // overwritten here, so the mapping status stays truthful.
      stagedBindings = stored ? { ...stored } : { ...previousEffective };
    } else {
      stagedBindings = (this.controlBindings && typeof this.controlBindings === 'object'
        && !Array.isArray(this.controlBindings)) ? { ...this.controlBindings } : undefined;
    }
    const staged = { scheme: next, bindings: stagedBindings };
    if (next === 'Custom') this._pendingOpenMappingOnCustom = true;
    // Offline taps must not freeze the rows: the pending state is only
    // entered when a send can actually be in flight. The send below still
    // runs (and warns) as today; the display stays authoritative either way.
    if (window.webSocketManager && window.webSocketManager.isConnected) {
      this._beginMappingPending(staged, 'scheme');
    } else {
      this._pendingOpenMappingOnCustom = false;
    }
    // Displayed values do NOT flip here: they update when the authoritative
    // state/ack for this send arrives (or the watchdog/connection recovers).
    this.sendCurrentRuntimeSettings(staged);
  },

  onEditMappingAction: function(event) {
    // The Edit row never cycles schemes; it only opens the sub-panel, and
    // only while the authoritative scheme is Custom.
    if (this.controlScheme !== 'Custom') return;
    this._openMapping();
  },

  _openMapping: function() {
    if (this.calibrationOpen || this.keypadOpen) return;
    this.mappingOpen = true;
    this._updateMappingUi();
    this._layoutContent();
    this._syncInteractiveTargets();
  },

  onMappingDoneAction: function() {
    if (!this.mappingOpen) return;
    this.mappingOpen = false;
    // Every mapping edit is already sent by its own row tap (staged override
    // + _beginMappingPending when connected; row taps are ignored while a
    // send is pending, so an in-flight draft already carries these exact
    // bindings). The displayed draft only ever shows authoritative values,
    // so re-sending it here would duplicate the last applied packet OUTSIDE
    // the pending protocol: the duplicate arms the server's one-in-flight
    // guard with no panel pending to gate the next tap, and the next
    // legitimate send is spuriously rejected. Close and refresh from
    // authoritative state only; restores the tab layout and the normal
    // interactive set without changing the active tab.
    this.updateControlControls();
  },

  onMappingInputAction: function(input) {
    if (!this.mappingOpen) return;
    // While a mapping send is pending, ignore taps so rapid input can never
    // send divergent drafts.
    if (this.controlMappingPending) return;
    const base = (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings))
      ? { ...this.controlBindings }
      : { ...this._effectiveControlBindings() };
    const options = this._compatibleActionsFor(input);
    if (!options.length) return;
    const current = base[input];
    const at = options.indexOf(current);
    // A value outside the table (e.g. a corrupt stored draft) steps to the
    // first compatible entry instead of sticking on the invalid one.
    const next = at !== -1 ? options[(at + 1) % options.length] : options[0];
    if (next === 'engage') {
      // Exactly-one-engage transfer: the tapped input takes Engage and every
      // other input currently holding it falls back to None.
      for (const other of Object.keys(base)) {
        if (other !== input && base[other] === 'engage') {
          base[other] = 'none';
        }
      }
    }
    base[input] = next;
    // Stage + send without mutating the displayed draft: labels flip when
    // the authoritative state/ack for this send arrives. Offline taps skip
    // the pending freeze (same gate as the scheme row); the send below still
    // runs (and warns) as today.
    const staged = { scheme: this.controlScheme, bindings: base };
    if (window.webSocketManager && window.webSocketManager.isConnected) {
      this._beginMappingPending(staged, 'mapping-row');
    }
    this.sendCurrentRuntimeSettings(staged);
  },

  _updateMappingUi: function() {
    if (!this.mappingGroup) return;
    const draft = this._mappingDraftBindings();
    (this.mappingInputOrder || []).forEach((input) => {
      const button = this.mappingButtonByInput && this.mappingButtonByInput[input];
      const component = button && button.components && button.components['vr-button'];
      if (component) {
        component.setText(`${this.mappingInputLabels[input]}: ${this._mappingActionLabel(draft[input])}`);
      }
    });
    const stored = (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings)) ? this.controlBindings : undefined;
    // No stored draft (never hydrated, never edited): nothing to validate,
    // so skip the resolver — this also keeps the fallback warn quiet until a
    // real draft exists.
    const result = stored ? this._mappingResolverResult(stored) : { fallback: false };
    if (this.mappingStatusText) {
      if (this.controlMappingUnconfirmed) {
        this.mappingStatusText.setAttribute('value', 'Mapping change not confirmed — verify the displayed values');
        this.mappingStatusText.setAttribute('color', '#EF9A9A');
      } else if (result.fallback) {
        this.mappingStatusText.setAttribute('value', 'Mapping invalid - Standard fallback active');
        this.mappingStatusText.setAttribute('color', '#EF9A9A');
      } else {
        this.mappingStatusText.setAttribute('value', 'Custom mapping active');
        this.mappingStatusText.setAttribute('color', '#b0bec5');
      }
    }
  },

  _normalizeWristPivotMode: function(value) {
    // Canonical Off/On contract; legacy "Full"/true maps to "On";
    // "Off"/false/undefined/null and anything invalid map to "Off".
    // Local mirror of the manager/backend normalizer so the panel stays
    // correct with stub managers that lack the static helper.
    if (value === true) return 'On';
    if (value === false || value === undefined || value === null) return 'Off';
    if (typeof value !== 'string') return 'Off';
    const text = value.trim();
    if (text === 'On' || text === 'Full') return 'On';
    if (text === 'Off') return 'Off';
    const lower = text.toLowerCase();
    if (lower === 'true' || lower === 'on' || lower === 'full') return 'On';
    return 'Off';
  },

  _hasValidPivotOffsetForHand: function(hand) {
    // Same validity rule as the live teleop path: the mode only takes
    // effect when THIS hand has a finite [x, y, z] offset_m record.
    // Prefer the manager's single validated helper when available.
    const manager = (typeof window !== 'undefined') ? window.webSocketManager : null;
    const record = (this.calibrationState || {})[hand];
    if (manager && typeof manager._validWristPivotOffset === 'function') {
      try {
        return manager._validWristPivotOffset(record) !== null;
      } catch (_) { /* fall through to the manual check below */ }
    }
    const value = record && record.offset_m;
    if (!Array.isArray(value) || value.length !== 3) return false;
    return value.map(Number).every(Number.isFinite);
  },

  _wristPivotCalibrationSuffix: function() {
    // The selected token stays visible, but the EFFECTIVE behavior is
    // explicit: without a valid calibration for the selected hand the live
    // path runs the exact Off baseline, so the label says so.
    if (this._hasValidPivotOffsetForHand(this.calibrationHand)) return ' (Calibrated)';
    return ' (no calibration → Off)';
  },

  onWristPivotCompensationButtonAction: function(event) {
    // Refuse to cycle while disconnected: sendCurrentRuntimeSettings drops
    // the packet when there is no connection, and mutating the state anyway
    // would leave the control advertising a mode that was never delivered
    // (same guard shape as the reset action).
    if (!window.webSocketManager || !window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; wrist-pivot mode not changed');
      return;
    }
    // Mutual exclusion: while Natural Arc is On the pivot control is
    // disabled and non-interactive; a stray activation must never enable it.
    if (this.naturalWristArc === 'On') {
      this.wristPivotCompensation = 'Off';
      this.updateControlControls();
      return;
    }
    // 2-state toggle: Off <-> On.
    const current = this._normalizeWristPivotMode(this.wristPivotCompensation);
    this.wristPivotCompensation = current === 'On' ? 'Off' : 'On';
    this.updateControlControls();
    this.sendCurrentRuntimeSettings();
  },

  onNaturalWristArcButtonAction: function(event) {
    // Refuse to toggle while disconnected: sendCurrentRuntimeSettings drops
    // the packet when there is no connection, and mutating the state anyway
    // would leave the control advertising a mode that was never delivered
    // (same guard shape as the pivot handler above).
    if (!window.webSocketManager || !window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; natural wrist arc not changed');
      return;
    }
    const next = this.naturalWristArc === 'On' ? 'Off' : 'On';
    this.naturalWristArc = next;
    if (next === 'On') {
      // Mutual exclusion: enabling Arc immediately forces pivot Off locally,
      // repaints/disables the pivot row, and sends canonical settings.
      // Disabling Arc re-enables the pivot row but leaves it Off;
      // pivot is NEVER auto-enabled.
      this.wristPivotCompensation = 'Off';
    }
    this.updateControlControls();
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
    // A connection-status change starts a new runtime session: the backend's
    // runtime_settings_revision resets to 0 on restart, so the revision
    // tracker resets here and the first state/ack of the new connection is
    // accepted. The stale-guard in onRuntimeSettingsState/onRuntimeSettingsAck
    // still drops out-of-order messages within the session.
    this.runtimeSettingsRevision = -1;
    // A live connection update cancels any pending reject-ack restore.
    if (this._statusRestoreTimer) {
      clearTimeout(this._statusRestoreTimer);
      this._statusRestoreTimer = null;
    }
    // A connection change ends any in-flight mapping send: the rows
    // re-enable on the still-authoritative display (never left disabled).
    this._clearMappingPending();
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
      this._stopCalibrationCountdown();
      // A disconnect can arrive after the manager has already cleared its
      // capture object (or while processing a result). Always remove the
      // scene-root HOME aid and reset its UI state on this lifecycle boundary.
      this._removeCalibrationHomeGuide();
      this.calibrationHomeCaptured = false;
      if (this.calibrationOpen) {
        if (typeof window.webSocketManager?.cancelWristPivotCapture === 'function') {
          window.webSocketManager.cancelWristPivotCapture('connection lost');
        }
        if (typeof window.webSocketManager?.setWristPivotCalibrationActive === 'function') {
          window.webSocketManager.setWristPivotCalibrationActive(false);
        }
        this.calibrationPhase = 'error';
        this.calibrationResult = { valid: false, reason: 'WebSocket disconnected' };
        this._updateCalibrationUi();
      }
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
    this._clearMappingPendingTimer();
    this.controlMappingPending = null;
    this._pendingOpenMappingOnCustom = false;
    this.controlMappingUnconfirmed = false;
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
    removeAction(this.wristPivotCompensationButton, this.onWristPivotCompensationButtonAction);
    removeAction(this.naturalWristArcButton, this.onNaturalWristArcButtonAction);
    removeAction(this.jointClampButton, this.onJointClampButtonAction);
    removeAction(this.endEffectorClampButton, this.onEndEffectorClampButtonAction);
    removeAction(this.jointCustomButton, this.onJointCustomButtonAction);
    removeAction(this.endEffectorCustomButton, this.onEndEffectorCustomButtonAction);
    removeAction(this.controlSchemeButton, this.onControlSchemeButtonAction);
    removeAction(this.editMappingButton, this.onEditMappingAction);
    (this.mappingRowButtons || []).forEach((button) => {
      if (button) button.removeEventListener('button-action', button._websocketPanelActionHandler);
    });
    if (this.mappingDoneButton) {
      this.mappingDoneButton.removeEventListener('button-action',
        this.mappingDoneButton._websocketPanelActionHandler || this.onMappingDoneAction);
    }
    this.mappingOpen = false;
    removeAction(this.wristPivotButton, this.onWristPivotButtonAction);
    [this.calibrationHandButton, this.calibrationStartButton, this.calibrationReadyButton, this.calibrationSaveButton,
      this.calibrationRetryButton, this.calibrationClearButton, this.calibrationCancelButton]
      .forEach((button) => removeAction(button));
    (this.keypadButtons || []).forEach((button) => {
      if (button) button.removeEventListener('button-action', button._websocketPanelActionHandler);
    });
    this.keypadOpen = false;
    this.calibrationOpen = false;
    this._removeCalibrationHomeGuide();
    this._stopCalibrationCountdown();
    if (typeof window.webSocketManager?.cancelWristPivotCapture === 'function') {
      window.webSocketManager.cancelWristPivotCapture('panel removed');
    }
    if (typeof window.webSocketManager?.setWristPivotCalibrationActive === 'function') {
      window.webSocketManager.setWristPivotCalibrationActive(false);
    }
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
    window.removeEventListener('telerobot-wrist-pivot-state', this.onWristPivotState);
    window.removeEventListener('telerobot-wrist-pivot-result', this.onWristPivotResult);
    window.removeEventListener('telerobot-wrist-pivot-saved', this.onWristPivotSaved);
    window.removeEventListener('telerobot-wrist-pivot-cleared', this.onWristPivotCleared);
    window.removeEventListener('telerobot-wrist-pivot-capture-failed', this.onWristPivotCaptureFailed);
    window.removeEventListener('telerobot-wrist-pivot-capture-started', this.onWristPivotCaptureStarted);
    window.removeEventListener('telerobot-wrist-pivot-capture-phase', this.onWristPivotCapturePhase);
    window.removeEventListener('telerobot-wrist-pivot-capture-countdown', this.onWristPivotCaptureCountdown);
    window.removeEventListener('telerobot-wrist-pivot-capture-go', this.onWristPivotCaptureGo);
    window.removeEventListener('telerobot-wrist-pivot-capture-processing', this.onWristPivotCaptureProcessing);
    window.removeEventListener('telerobot-wrist-pivot-capture-progress', this.onWristPivotCaptureProgress);
    window.removeEventListener('telerobot-wrist-pivot-home-captured', this.onWristPivotHomeCaptured);
    window.removeEventListener('telerobot-wrist-pivot-home-readiness', this.onWristPivotHomeReadiness);
    window.removeEventListener('telerobot-ar-unsupported', this.onArUnsupported);
    window.removeEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    if (this.panel && this.onPanelGrabEnd) {
      this.panel.removeEventListener('grab-end', this.onPanelGrabEnd);
    }
    if (this.panel && this.onPanelGrabStart) {
      this.panel.removeEventListener('grab-start', this.onPanelGrabStart);
    }

    if (this.panel && this.panel.parentNode) {
      this.panel.parentNode.removeChild(this.panel);
    }
  }
});
