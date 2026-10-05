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
    // E1 universal wrist roll speed (Slow/Normal/Fast, default Normal).
    this.wristRollSpeedMode = 'Normal';
    // E1.3 pre-hydration speed gate: per-key dirty flags following the same
    // partial-packet rule as clamps/mapping. Each speed key is sent only
    // after authoritative hydration or an intentional user change of that
    // key this session, so a pre-hydration send of an unrelated setting can
    // never clobber persisted speeds with defaults.
    this.gripperSpeedDirty = false;
    this.wristRollSpeedDirty = false;
    this.naturalWristArc = 'Off';
    this.jointClampMode = 'Medium';
    this.endEffectorClampMode = 'Medium';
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
    // Watchdog-era flag: set when a staged mapping send is never confirmed,
    // cleared by the next authoritative mapping hydration. While set the
    // mapping sub-panel shows an explicit "not confirmed" warning instead of
    // silently re-enabling.
    this.controlMappingUnconfirmed = false;
    // Dedicated Controller Mapping sub-panel (modal like keypad).
    this.mappingOpen = false;
    // Local-draft mapping editor: while the sub-panel is open, row taps and
    // scheme taps mutate ONLY this panel-local draft ({scheme, bindings}).
    // Nothing is sent until an explicit Apply commits exactly one
    // runtime_settings packet; Back discards the draft without sending.
    // Cycling is non-destructive: a tap sets ONLY the tapped row, so the
    // draft may transiently hold zero or multiple Clutches and validation
    // (exactly-one-engage) reports the problem instead of auto-repairing it.
    this._mappingDraft = null;
    // Brief post-Apply confirmation: set when a mapping-apply send is
    // confirmed by the authoritative state/ack, cleared by the next editor
    // open, connection change, remove(), or a short timer. While set the
    // (closed) mapping status reads "Mapping applied".
    this._mappingAppliedFlash = false;
    this._mappingAppliedFlashTimer = null;
    // Requirement 13 contextual rows: true while the EFFECTIVE mapping uses
    // the corresponding gripper action. Hidden rows keep stored values.
    this.triggerRowVisible = true;
    this.gripSpeedRowVisible = true;
    // E1: wrist roll speed row mirrors the grip-speed hidden convention.
    this.wristRollRowVisible = true;
    // E1 session precision display (never a setting): mirrors the shared
    // browser resolver level; refreshed from the precision-change broadcast
    // and from isPrecisionActive() on every control refresh.
    this.precisionActive = false;
    this._precisionUnsubscribe = null;
    this._onPrecisionChangeEvent = null;
    // Fixed sub-panel content: one row per supported input in display order,
    // with short VR-readable labels on both sides of the colon.
    this.mappingInputOrder = [
      'grip', 'trigger', 'face_primary', 'face_secondary',
      'thumbstick_y', 'thumbstick_x'
    ];
    this.mappingInputLabels = {
      grip: 'Grip',
      trigger: 'Trigger',
      face_primary: 'A / X',
      face_secondary: 'B / Y',
      thumbstick_y: 'Thumbstick Up / Down',
      thumbstick_x: 'Thumbstick Left / Right'
    };
    this.mappingActionLabels = {
      none: 'None',
      engage: 'Clutch',
      gripper_analog: 'Gripper Analog',
      gripper_open: 'Gripper Open',
      gripper_close: 'Gripper Close',
      wrist_roll_analog: 'Wrist Roll Analog',
      wrist_roll_left: 'Wrist Roll Left',
      wrist_roll_right: 'Wrist Roll Right',
      precision_toggle: 'Precision Mode'
    };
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
    this.d1bDiagnosticsEnabled = !!(window.telerobotConfig && window.telerobotConfig.d1bDiagnosticsEnabled === true);
    this.d1bOpen = false;
    this.testingOpen = false;
    this.d1bCaptureRecording = false;
    this.d1bLastUiPollMs = 0;
    // Testing-tab live telemetry (server push, no JS timing computation).
    // The last VALID sample is cached so the tab can render a "Last session
    // (completed)" label after active goes false; "unavailable" only shows
    // when no valid sample ever arrived.
    this.teleopTelemetry = null;
    this.teleopTelemetryHasSample = false;
    this._onTeleopTelemetryEvent = null;
    
    // Bind methods
    this.onConnectButtonAction = this.onConnectButtonAction.bind(this);
    this.onConnectButtonPress = this.onConnectButtonPress.bind(this);
    this.onScaleButtonAction = this.onScaleButtonAction.bind(this);
    this.onTriggerModeButtonAction = this.onTriggerModeButtonAction.bind(this);
    this.onSmoothingButtonAction = this.onSmoothingButtonAction.bind(this);
    this.onGripSpeedButtonAction = this.onGripSpeedButtonAction.bind(this);
    this.onWristRollSpeedButtonAction = this.onWristRollSpeedButtonAction.bind(this);
    this.onControlSchemeButtonAction = this.onControlSchemeButtonAction.bind(this);
    this.onMappingApplyAction = this.onMappingApplyAction.bind(this);
    this.onMappingBackAction = this.onMappingBackAction.bind(this);
    this.onMappingNavAction = this.onMappingNavAction.bind(this);
    this.onNaturalWristArcButtonAction = this.onNaturalWristArcButtonAction.bind(this);
    this.onMovementClampsButtonAction = this.onMovementClampsButtonAction.bind(this);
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
    this.onTestingTabAction = this.onTestingTabAction.bind(this);
    this.onTestingCaptureStartAction = this.onTestingCaptureStartAction.bind(this);
    this.onTestingCaptureStopAction = this.onTestingCaptureStopAction.bind(this);
    this.onTeleopTelemetry = this.onTeleopTelemetry.bind(this);
    this.onD1bStartAction = this.onD1bStartAction.bind(this);
    this.onD1bStopAction = this.onD1bStopAction.bind(this);
    this.onD1bDownloadAction = this.onD1bDownloadAction.bind(this);
    this.onD1bSavePcAction = this.onD1bSavePcAction.bind(this);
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
    // Live teleop telemetry from the backend (server-computed only).
    this._onTeleopTelemetryEvent = (event) => this.onTeleopTelemetry(event);
    window.addEventListener('telerobot-teleop-telemetry', this._onTeleopTelemetryEvent);
    window.addEventListener('telerobot-ar-unsupported', this.onArUnsupported);
    window.addEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    // E1 precision status: reflect the shared resolver level (display
    // only). Prefer the direct subscription; the toggle broadcast keeps
    // older harnesses without it current.
    try {
      const bindingsApi = this._bindingsLib();
      if (bindingsApi && typeof bindingsApi.onPrecisionChange === 'function') {
        this._precisionUnsubscribe = bindingsApi.onPrecisionChange((active) => {
          this.precisionActive = active === true;
          this._updatePrecisionText();
        });
      }
    } catch (_) { /* precision display is best-effort */ }
    try {
      this._onPrecisionChangeEvent = (event) => {
        this.precisionActive = !!(event && event.detail && event.detail.active);
        this._updatePrecisionText();
      };
      window.addEventListener('telerobot-precision-change', this._onPrecisionChangeEvent);
    } catch (_) { /* precision display is best-effort */ }
    try {
      this._refreshPrecisionFromBindings();
    } catch (_) { /* precision display is best-effort */ }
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
    // E1: unknown wrist tokens keep the last displayed mode (same
    // conservative rule as the other enumerated settings); absence keeps
    // the Normal default from init.
    if (settings.wrist_roll_speed_mode === 'Slow'
      || settings.wrist_roll_speed_mode === 'Normal'
      || settings.wrist_roll_speed_mode === 'Fast') {
      this.wristRollSpeedMode = settings.wrist_roll_speed_mode;
    }
    // Obsolete removed setting keys are ignored (never surfaced or applied).
    if (settings.natural_wrist_arc === 'On' || settings.natural_wrist_arc === 'Off') this.naturalWristArc = settings.natural_wrist_arc;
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
      // updates the display but leaves the pending send armed. Confirming a
      // Custom scheme never auto-opens the editor: only the always-visible
      // Custom Controller Mapping nav row opens it.
      this._endMappingPending(true);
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
    const hadMappingPending = !!this.controlMappingPending;
    this.onRuntimeSettingsState(event);
    // The ack confirms the staged mapping send (accepted or rejected): the
    // display now shows the authoritative values, so any pending send is
    // over even when the broadcast did not match the staged values. Only an
    // ACCEPTED apply flashes "Mapping applied": a rejection must never show
    // it (the rejection/quiet status applies instead).
    if (this.controlMappingPending) {
      this._endMappingPending(ack.accepted === true);
    } else if (hadMappingPending && ack.accepted !== true && this._mappingAppliedFlash) {
      // The state path above already flashed on a coincidental match: a
      // rejected apply must not keep it.
      this._mappingAppliedFlash = false;
      if (this._mappingAppliedFlashTimer) {
        clearTimeout(this._mappingAppliedFlashTimer);
        this._mappingAppliedFlashTimer = null;
      }
      this.updateControlControls();
    }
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

  createPanel: function() {
    const { width, height, position } = this.data;
    // All content uses these fixed local coordinates inside the content
    // wrapper so changing tabs refits the root box around the fixed top
    // edge without moving the header in the world.
    this.layout = {
      top: 0.40,
      statusY: 0.335,
      tabsY: 0.225,
      // First content row sits ~one row-step below the tab strip (tabs
      // bottom edge 0.192, first button top edge 0.123): a clean gap that
      // reclaims the air left by the removed Teleoperation title without
      // cramming. Row cadences below are unchanged.
      firstRowY: 0.090,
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
    // The panel has no top title: the connection status row + tab strip sit
    // directly under the top edge (status/tabs moved up into the reclaimed
    // title band), and the tab content starts at firstRowY.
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
    // Four-tab layout when Debug diagnostics are on (Control | General |
    // Recording | Testing); three tabs otherwise. The 4-tab strip narrows
    // each tab (width*0.225 at width*[-0.375,-0.125,0.125,0.375]) so all four
    // labels stay readable with non-overlapping hit regions. Testing is a
    // peer tab: never auto-selected, default stays general.
    if (this.d1bDiagnosticsEnabled) {
      this.layout.tabWidth = width * 0.225;
      this.layout.tabTextWidth = width * 0.21;
      this.tabControlButton = this._makeButton('Control', -width * 0.375, this.layout.tabsY, this.onControlTabAction, '#3949AB', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.tabGeneralButton = this._makeButton('General', -width * 0.125, this.layout.tabsY, this.onGeneralTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.tabRecordingButton = this._makeButton('Recording', width * 0.125, this.layout.tabsY, this.onRecordingTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.tabTestingButton = this._makeButton('Testing', width * 0.375, this.layout.tabsY, this.onTestingTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.contentWrapper.appendChild(this.tabControlButton);
      this.contentWrapper.appendChild(this.tabGeneralButton);
      this.contentWrapper.appendChild(this.tabRecordingButton);
      this.contentWrapper.appendChild(this.tabTestingButton);
    } else {
      this.tabControlButton = this._makeButton('Control', -width * 0.33, this.layout.tabsY, this.onControlTabAction, '#3949AB', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.tabGeneralButton = this._makeButton('General', 0, this.layout.tabsY, this.onGeneralTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.tabRecordingButton = this._makeButton('Recording', width * 0.33, this.layout.tabsY, this.onRecordingTabAction, '#455A64', false, this.layout.tabWidth, this.layout.tabTextWidth, 9);
      this.contentWrapper.appendChild(this.tabControlButton);
      this.contentWrapper.appendChild(this.tabGeneralButton);
      this.contentWrapper.appendChild(this.tabRecordingButton);
    }

    this.controlGroup = document.createElement('a-entity');
    this.generalGroup = document.createElement('a-entity');
    this.recordingGroup = document.createElement('a-entity');
    this.contentWrapper.appendChild(this.controlGroup);
    this.contentWrapper.appendChild(this.generalGroup);
    this.contentWrapper.appendChild(this.recordingGroup);
    if (this.d1bDiagnosticsEnabled) {
      this.testingGroup = document.createElement('a-entity');
      this.contentWrapper.appendChild(this.testingGroup);
    }

    const controlButton = (textValue, y, callback, color = '#455A64') => {
      const button = this._makeButton(textValue, 0, y, callback, color, false, this.layout.buttonWidth);
      this.controlGroup.appendChild(button);
      return button;
    };
    this.scaleButton = controlButton('Workspace Scale: 1:1', 0, this.onScaleButtonAction, '#3F51B5');
    this.triggerModeButton = controlButton('Trigger: Open', 0, this.onTriggerModeButtonAction, '#E91E63');
    this.smoothingButton = controlButton('Smooth: Balanced', 0, this.onSmoothingButtonAction, '#2196F3');
    this.gripSpeedButton = controlButton('Grip Speed: Normal', 0, this.onGripSpeedButtonAction, '#009688');
    // E1 universal wrist roll speed (same 3-way cycle style as grip speed).
    this.wristRollSpeedButton = controlButton('Wrist Roll Speed: Normal', 0, this.onWristRollSpeedButtonAction, '#00897B');
    this.naturalWristArcButton = controlButton('Natural Arc: Off', 0, this.onNaturalWristArcButtonAction, '#2E7D32');
    // ONE shared Movement Clamps cycle control (canonical order Off, Low,
    // Medium, High, Custom). A shared press sets BOTH jointClampMode and
    // endEffectorClampMode to the same token and sends one runtime_settings
    // payload with both fields. joint!=EE renders as display-only Mixed.
    this.movementClampsButton = controlButton('Movement Clamps: Medium', 0, this.onMovementClampsButtonAction, '#546E7A');
    this.jointCustomButton = controlButton('Joint Custom: 10 degrees', 0, this.onJointCustomButtonAction, '#607D8B');
    this.endEffectorCustomButton = controlButton('EE Custom: 100 mm', 0, this.onEndEffectorCustomButtonAction, '#607D8B');
    // B7 Phase D: full-width Control Scheme row (same style as the Natural
    // Arc row). It sits LAST so the established slots 0-7 and the
    // Custom packing cadence above are unchanged.
    this.controlSchemeButton = controlButton('Control Scheme: Standard', 0, this.onControlSchemeButtonAction, '#6A1B9A');
    // Single mapping navigation entry (Quest): a visually separated row,
    // always visible, that opens the mapping sub-page from any scheme. It
    // only opens the editor (seeding the local draft); nothing is sent. The
    // sub-page's back row discards an unapplied draft with the same
    // semantics as Back. The Control Scheme row keeps cycling schemes.
    this.mappingNavButton = controlButton('Custom Controller Mapping  >', 0, this.onMappingNavAction, '#37474F');
    // ONE shared Custom reference block (three lines). It is shown while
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
      // ('Low 6.25 · Medium 12.5 · High 25', 32 chars) fits its block on
      // ONE line with margin: 32/38 * 0.7912 ~= 0.666 <= 0.7912. All lines
      // share the same cell (0.7912/38 ~= 0.0208 per char, 0.7912/38.5 ~=
      // 0.0206 rendered), so nothing wraps or clips the 'mm'/'Hz'.
      item.setAttribute('wrap-count', '38');
      item.setAttribute('color', '#b0bec5');
      item.setAttribute('visible', false);
      this.controlGroup.appendChild(item);
      return item;
    };
    // Shared block: joint absolute-cap semantics, EE per-tick units, preset
    // values. Joints are absolute max jumps in degrees at any control rate;
    // only the EE clamp stays normalized per tick from its 30 Hz reference.
    // All required content is preserved in three lines (26/26/32 chars,
    // each <= 38 and each block <= 0.7912).
    this.customHelpLine1 = helpText('Custom joint: deg max jump');
    this.customHelpLine2 = helpText('Custom EE: mm/tick @ 30 Hz');
    this.customHelpLine3 = helpText('Low 6.25 · Medium 12.5 · High 25');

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
    // Testing is a top-level tab while Debug diagnostics are on: there is no
    // General-page Testing entry button and no modal navigation.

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
    // E1 compact precision status (display only, never a setting): one
    // short line under the Control rows reading "Precision: ON/OFF".
    // Positioned per-tick by _layoutContent; hidden off the Control tab.
    this.precisionStatusText = text('Precision: OFF', 0, 0, {
      width: width * 0.92, color: '#B0BEC5'
    });
    this.precisionStatusText.setAttribute('visible', false);
    this.controlRows = [
      this.scaleButton, this.triggerModeButton, this.smoothingButton,
      this.gripSpeedButton,
      this.wristRollSpeedButton,
      this.naturalWristArcButton,
      this.movementClampsButton,
      this.jointCustomButton, this.endEffectorCustomButton,
      this.controlSchemeButton, this.mappingNavButton
    ];
    this.generalRows = [
      this.connectButton, this.cameraVisibilityButton, this.terminalVisibilityButton,
      this.cameraRefreshButton, this.lockButton, this.resetButton
    ];
    this.recordingRows = [this.recordButton, this.discardButton, this.finalizeButton];

    // Testing tab content (Debug-gated peer tab, NOT a modal): the EXISTING
    // browser-local trace controls embedded directly (Teleop Trace), live
    // Teleop Performance values from the backend telemetry push, and the
    // Diagnostic Capture pair driving the existing recorder via a narrow
    // teleop_capture relay. Positions are seated by the testing branch of
    // _layoutContent.
    if (this.d1bDiagnosticsEnabled) {
      this.testingGroup.setAttribute('visible', false);
      const testingText = (value, color = '#CFD8DC', wrapCount = 42) => {
        const item = document.createElement('a-text');
        item.setAttribute('value', value);
        item.setAttribute('align', 'center');
        item.setAttribute('position', '0 0 0.018');
        item.setAttribute('width', this.layout.textWidth);
        item.setAttribute('color', color);
        item.setAttribute('wrap-count', String(wrapCount));
        this.testingGroup.appendChild(item);
        return item;
      };
      // Compact two-column metric rows: label left at x=-0.30, value right
      // at x=+0.30, each 0.28 wide so the nominal label right edge (-0.02)
      // clears the nominal value left edge (+0.02) by 0.04 m; the layout
      // gate guarantees a 0.03 m minimum (see test_b4_webxr_panel.js), leaving
      // 0.01 m of tolerance for renderer rounding. Wrap-count 20
      // keeps the longest token ('unavailable', 11 chars: 11*0.28/20.5 =
      // 0.15 <= 0.28) on one line. Non-interactive text only.
      this.testingPerfMetricWidth = 0.28;
      this.testingPerfMetricWrap = 20;
      this.testingPerfMetricPitch = 0.032;
      this.testingPerfMetricHalf = 0.012;
      const testingMetricText = (value, align, x) => {
        const item = document.createElement('a-text');
        item.setAttribute('value', value);
        item.setAttribute('align', align);
        item.setAttribute('position', `${x} 0 0.018`);
        item.setAttribute('width', this.testingPerfMetricWidth);
        item.setAttribute('wrap-count', String(this.testingPerfMetricWrap));
        item.setAttribute('color', '#CFD8DC');
        this.testingGroup.appendChild(item);
        return item;
      };
      const testingButton = (label, callback, color) => {
        const button = this._makeButton(label, 0, 0, callback, color, false, this.layout.buttonWidth);
        this.testingGroup.appendChild(button);
        return button;
      };
      this.testingTitleText = testingText('Testing', '#4DD0E1', 42);
      // Thin non-interactive divider between the tab strip and the Testing
      // title (same pattern as the mapping sub-panel): tabs bottom 0.192,
      // divider 0.172, title 0.135.
      this.testingDivider = document.createElement('a-box');
      this.testingDivider.setAttribute('width', width * 0.9);
      this.testingDivider.setAttribute('height', '0.008');
      this.testingDivider.setAttribute('depth', '0.004');
      this.testingDivider.setAttribute('color', '#37474F');
      this.testingGroup.appendChild(this.testingDivider);
      // Section 1: Teleop Trace (embedded browser-local trace controls).
      this.d1bTitleText = testingText('Teleop Trace');
      this.d1bStatusText = testingText('Stopped · 0 records');
      this.d1bSaveResultText = testingText('', '#CFD8DC', 42);
      this.d1bStartButton = testingButton('Start Trace', this.onD1bStartAction, '#2E7D32');
      this.d1bStopButton = testingButton('Stop Trace', this.onD1bStopAction, '#8D6E63');
      this.d1bSavePcButton = testingButton('Save Trace to PC', this.onD1bSavePcAction, '#1565C0');
      this.d1bDownloadButton = testingButton('Download Trace', this.onD1bDownloadAction, '#455A64');
      this.d1bHelpText = testingText('Records detailed teleoperation timing, input cadence, safety, and robot I/O diagnostics for troubleshooting.', '#CFD8DC', 42);
      // Section 2: Teleop Performance (live backend values, no JS timing).
      // Compact two-column rows, one metric per row: status line above the
      // rows, then 9 label/value pairs sharing the 0.032 pitch.
      this.testingPerfLabel = testingText('Teleop Performance');
      this.testingPerfStatusText = testingText('unavailable', '#CFD8DC', 42);
      this.testingPerfMetricKeys = [
        'actual', 'work', 'jitter', 'overruns', 'quest_age',
        'ik', 'robot_read', 'robot_send', 'command_path'
      ];
      this.testingPerfMetricLabels = {
        actual: 'Actual', work: 'Work', jitter: 'Jitter p95',
        overruns: 'Overruns', quest_age: 'Quest age', ik: 'IK',
        robot_read: 'Robot read', robot_send: 'Robot send',
        command_path: 'Command path'
      };
      this.testingPerfRowLabels = {};
      this.testingPerfRowValues = {};
      for (const key of this.testingPerfMetricKeys) {
        this.testingPerfRowLabels[key] = testingMetricText(this.testingPerfMetricLabels[key], 'left', -0.30);
        this.testingPerfRowValues[key] = testingMetricText('unavailable', 'right', 0.30);
      }
      // Section 3: Diagnostic Capture (existing backend recorder relay).
      this.testingCaptureLabel = testingText('Diagnostic Capture');
      this.testingCaptureStatusText = testingText('Stopped', '#CFD8DC', 42);
      // Last-capture line shows the DIRECTORY BASENAME ONLY (never the full
      // absolute path in-headset; the full path stays in desktop/log/
      // metadata untouched).
      this.testingCaptureNameText = testingText('', '#CFD8DC', 42);
      this.testingCaptureStartButton = testingButton('Start Capture', this.onTestingCaptureStartAction, '#2E7D32');
      this.testingCaptureStopButton = testingButton('Stop Capture', this.onTestingCaptureStopAction, '#8D6E63');
      this.testingCaptureHelpText = testingText('Debug Mode enables diagnostics capability only. Capture defaults OFF and never auto-starts.', '#CFD8DC', 42);
      this.testingRows = [
        this.d1bStartButton, this.d1bStopButton, this.d1bSavePcButton,
        this.d1bDownloadButton,
        this.testingCaptureStartButton, this.testingCaptureStopButton
      ];
      this._updateD1bCaptureUi();
      this._updateTestingTelemetryUi();
    }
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
    // B7 Phase D: dedicated Custom Controller Mapping sub-panel. Same modal
    // mechanics as the keypad: created ONCE and reused, full-width
    // one-row-per-input buttons (comfortable raycast targets at the
    // existing row height), an amber non-blocking warning line, a short
    // status line, an explicit Apply button (commits the local draft with
    // exactly one send; disabled while the draft is invalid), and a back
    // row (discards the draft without sending). No controller diagram or
    // drag UI. Exact positions are assigned by the mapping branch of
    // _layoutContent; the fitted panel grows downward so everything fits
    // without paging. The tab strip stays visible above the sub-page with a
    // divider + clear vertical gap before the mapping title, and the tabs
    // stay interactive: tapping one discards the draft and switches.
    this.mappingGroup = document.createElement('a-entity');
    this.mappingGroup.setAttribute('visible', false);
    this.contentWrapper.appendChild(this.mappingGroup);
    const mappingText = (value, y, color = '#ffffff') => {
      const item = document.createElement('a-text');
      item.setAttribute('value', value);
      item.setAttribute('align', 'center');
      item.setAttribute('anchor', 'center');
      item.setAttribute('baseline', 'center');
      item.setAttribute('position', `0 ${y} 0.015`);
      // Bounded, wrapping user-facing text: the width is the 0.7912 content
      // block and wrap-count 38 matches the shared help block, so a long
      // single-line notice can never render wider than the plane or collide
      // with the status line below it (the mapping branch of _layoutContent
      // additionally reserves wrapped lines before seating Apply/Back).
      item.setAttribute('width', this.layout.textWidth);
      item.setAttribute('wrap-count', '38');
      item.setAttribute('color', color);
      this.mappingGroup.appendChild(item);
      return item;
    };
    this.mappingTitleText = mappingText('Custom Controller Mapping', 0.08);
    // Thin non-interactive divider between the tab strip and the mapping
    // title: the tabs stay visible (and interactive) above the sub-page, so
    // the title never sits directly under them. Seated by the mapping
    // branch of _layoutContent.
    this.mappingDivider = document.createElement('a-box');
    this.mappingDivider.setAttribute('width', width * 0.9);
    this.mappingDivider.setAttribute('height', '0.008');
    this.mappingDivider.setAttribute('depth', '0.004');
    this.mappingDivider.setAttribute('color', '#37474F');
    this.mappingGroup.appendChild(this.mappingDivider);
    this.mappingNoticeText = mappingText('', -0.50, '#FFE082');
    this.mappingNoticeText.setAttribute('visible', false);
    this.mappingStatusText = mappingText('', -0.86, '#b0bec5');
    this.mappingRowButtons = [];
    this.mappingButtonByInput = {};
    this.mappingInputOrder.forEach((input) => {
      const label = `${this.mappingInputLabels[input]}: ${this._mappingActionLabel('none')}`;
      const button = this._makeButton(label, 0, 0, () => this.onMappingInputAction(input), '#455A64', false, this.layout.buttonWidth);
      this.mappingGroup.appendChild(button);
      this.mappingRowButtons.push(button);
      this.mappingButtonByInput[input] = button;
    });
    this.mappingApplyButton = this._makeButton('Apply', 0, -0.94, this.onMappingApplyAction, '#4CAF50', false, this.layout.buttonWidth);
    this.mappingGroup.appendChild(this.mappingApplyButton);
    this.mappingBackButton = this._makeButton('\u2190 Back to Controls', 0, -1.02, this.onMappingBackAction, '#455A64', false, this.layout.buttonWidth);
    this.mappingGroup.appendChild(this.mappingBackButton);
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
    // Tabs stay interactive while the mapping sub-page is open. Selecting
    // any tab (including the already-active one) discards the local mapping
    // draft, sends nothing, closes the sub-page, and switches immediately:
    // no confirmation, no logging. Returning later shows the normal page
    // with the applied mappings.
    if (this.mappingOpen) {
      this.mappingOpen = false;
      this._mappingDraft = null;
      // Tab exit discards the draft and closes the sub-page: restore normal
      // input processing, still released/rearmed (fresh Clutch press needed).
      this._setMappingEditorActive(false);
    }
    // Testing is a peer tab while Debug diagnostics are on; otherwise the
    // whitelist is exactly the three classic tabs. Never auto-selects
    // Testing: an unknown token falls back to general.
    const allowed = this.d1bDiagnosticsEnabled
      ? ['control', 'general', 'recording', 'testing']
      : ['control', 'general', 'recording'];
    this.activeTab = allowed.includes(tab) ? tab : 'general';
    this.controlGroup?.setAttribute('visible', this.activeTab === 'control');
    this.generalGroup?.setAttribute('visible', this.activeTab === 'general');
    this.recordingGroup?.setAttribute('visible', this.activeTab === 'recording');
    this.testingGroup?.setAttribute('visible', this.activeTab === 'testing');
    // Full repaint (superset of layout + interactive sync): restores the tab
    // page from the authoritative applied state after a discard.
    this.updateControlControls();
    this.tabControlButton?.components['vr-button']?.setColor(
      this.activeTab === 'control' ? '#3949AB' : '#263238'
    );
    this.tabGeneralButton?.components['vr-button']?.setColor(
      this.activeTab === 'general' ? '#3949AB' : '#263238'
    );
    this.tabRecordingButton?.components['vr-button']?.setColor(
      this.activeTab === 'recording' ? '#3949AB' : '#263238'
    );
    this.tabTestingButton?.components['vr-button']?.setColor(
      this.activeTab === 'testing' ? '#3949AB' : '#263238'
    );
  },

  tick: function(time) {
    // The Debug flag is injected per page load (no live toggle exists). If it
    // ever reads off while the Testing tab is selected, fall back to General.
    if (!this.d1bDiagnosticsEnabled) {
      if (this.activeTab === 'testing') {
        this._setActiveTab('general');
      }
      this.testingOpen = false;
      this.d1bOpen = false;
      return;
    }
    // The 500 ms status poll runs while the Testing tab is active.
    if (this.activeTab !== 'testing' || time - this.d1bLastUiPollMs < 500) return;
    this.d1bLastUiPollMs = time;
    this._updateD1bCaptureUi();
  },

  _updateD1bCaptureUi: function() {
    if (!this.d1bDiagnosticsEnabled || !this.d1bStatusText) return;
    const api = window.__telerobotD1B;
    let count = 0;
    try {
      count = typeof api?.count === 'function' ? api.count() : 0;
    } catch (_) { count = 0; }
    const label = this.d1bCaptureRecording ? 'Recording' : 'Stopped';
    this.d1bStatusText.setAttribute('value', `${label} · ${count} records`);
    this.d1bStatusText.setAttribute('color', this.d1bCaptureRecording ? '#A5D6A7' : '#CFD8DC');
    this.setButtonDisabled(this.d1bStartButton, this.d1bCaptureRecording || this.d1bSavePending || typeof api?.start !== 'function');
    this.setButtonDisabled(this.d1bStopButton, !this.d1bCaptureRecording || typeof api?.stop !== 'function');
    this.setButtonDisabled(this.d1bSavePcButton, count === 0 || this.d1bCaptureRecording || this.d1bSavePending || typeof api?.saveToPc !== 'function');
    this.setButtonDisabled(this.d1bDownloadButton, count === 0 || typeof api?.download !== 'function');
  },

  // Testing is a peer tab: selecting it switches tabs (never a modal, no
  // Back navigation). There is no General-page Testing entry anymore.
  onTestingTabAction: function() { this._setActiveTab('testing'); },

  // Live teleop telemetry from the backend (server-computed only; the panel
  // never computes timing). Caches the LAST VALID sample so the tab renders
  // "Last session (completed)" after active goes false.
  onTeleopTelemetry: function(event) {
    if (!this.d1bDiagnosticsEnabled) return;
    const detail = (event && event.detail) || {};
    const metrics = detail.teleop_metrics;
    const capture = detail.capture;
    const validMetrics = metrics && typeof metrics === 'object' && !Array.isArray(metrics);
    const validCapture = capture && typeof capture === 'object' && !Array.isArray(capture);
    if (!validMetrics && !validCapture) return;
    this.teleopTelemetry = {
      active: detail.active === true,
      teleop_metrics: validMetrics ? { ...metrics } : null,
      capture: validCapture ? { ...capture } : null
    };
    if (validMetrics) this.teleopTelemetryHasSample = true;
    this._updateTestingTelemetryUi();
  },

  _telemetryNumber: function(value, digits) {
    if (typeof value === 'boolean' || value === null || value === undefined) return null;
    const number = Number(value);
    if (!Number.isFinite(number)) return null;
    return number.toFixed(digits === undefined ? 1 : digits);
  },

  // In-headset capture rendering shows the DIRECTORY BASENAME ONLY (e.g.
  // quest_motion_20261005_081630). The full absolute path stays in
  // desktop/log/metadata untouched; only the panel text is shortened.
  _testingCaptureBasename: function(path) {
    try {
      const raw = String(path == null ? '' : path);
      if (!raw) return '';
      const parts = raw.split(/[\\/]+/).filter(Boolean);
      return parts.length ? parts[parts.length - 1] : '';
    } catch (_) { return ''; }
  },

  _updateTestingTelemetryUi: function() {
    if (!this.d1bDiagnosticsEnabled) return;
    if (!this.testingPerfStatusText || !this.testingCaptureStatusText) return;
    const sample = this.teleopTelemetry;
    const metrics = (sample && sample.teleop_metrics) || null;
    // Performance section: status line above 9 two-column rows. Status is
    // Active (live), Last session (completed) (cached), or unavailable
    // (no valid sample ever). Every row always shows a value or
    // 'unavailable' so no telemetry is dropped from state.
    const setRow = (key, value) => {
      try {
        if (this.testingPerfRowValues && this.testingPerfRowValues[key]) {
          this.testingPerfRowValues[key].setAttribute('value', value);
        }
      } catch (_) { /* display must never break telemetry */ }
    };
    if (!metrics) {
      this.testingPerfStatusText.setAttribute('value', 'unavailable');
      this.testingPerfStatusText.setAttribute('color', '#CFD8DC');
      if (this.testingPerfMetricKeys) {
        for (const key of this.testingPerfMetricKeys) setRow(key, 'unavailable');
      }
    } else {
      const status = sample && sample.active === true ? 'Active' : 'Last session (completed)';
      this.testingPerfStatusText.setAttribute('value', status);
      this.testingPerfStatusText.setAttribute('color', '#CFD8DC');
      const actual = this._telemetryNumber(metrics.actual_hz);
      const work = this._telemetryNumber(metrics.work_ms);
      const jitter = this._telemetryNumber(metrics.jitter_p95_ms);
      const questAge = this._telemetryNumber(metrics.quest_receive_age_ms);
      const overruns = metrics.overruns;
      const cycles = metrics.cycle_count;
      setRow('actual', actual !== null ? `${actual} Hz` : 'unavailable');
      setRow('work', work !== null ? `${work} ms` : 'unavailable');
      setRow('jitter', jitter !== null ? `${jitter} ms` : 'unavailable');
      setRow('overruns', (typeof overruns === 'number' && typeof cycles === 'number')
        ? `${overruns}/${cycles}` : 'unavailable');
      setRow('quest_age', questAge !== null ? `${questAge} ms` : 'unavailable');
      const ik = this._telemetryNumber(metrics.ik_ms);
      const read = this._telemetryNumber(metrics.robot_read_ms);
      const send = this._telemetryNumber(metrics.robot_send_ms);
      const cmd = this._telemetryNumber(metrics.command_path_ms);
      setRow('ik', ik !== null ? `${ik} ms` : 'unavailable');
      setRow('robot_read', read !== null ? `${read} ms` : 'unavailable');
      setRow('robot_send', send !== null ? `${send} ms` : 'unavailable');
      setRow('command_path', cmd !== null ? `${cmd} ms` : 'unavailable');
    }
    // Capture: status line + basename-only last-capture line.
    const capture = (sample && sample.capture) || null;
    if (!capture) {
      this.testingCaptureStatusText.setAttribute('value', 'Stopped');
      this.testingCaptureStatusText.setAttribute('color', '#CFD8DC');
      if (this.testingCaptureNameText) this.testingCaptureNameText.setAttribute('value', '');
    } else if (capture.active === true) {
      const n = Number(capture.samples);
      const dur = Number(capture.duration_s);
      let line = `Recording · ${Number.isFinite(n) ? Math.max(0, Math.floor(n)) : 0} samples`;
      if (Number.isFinite(dur)) line += ` · ${dur.toFixed(1)} s`;
      this.testingCaptureStatusText.setAttribute('value', line);
      this.testingCaptureStatusText.setAttribute('color', '#A5D6A7');
      if (this.testingCaptureNameText) this.testingCaptureNameText.setAttribute('value', '');
    } else if (typeof capture.path === 'string' && capture.path) {
      this.testingCaptureStatusText.setAttribute('value', 'Stopped');
      this.testingCaptureStatusText.setAttribute('color', '#CFD8DC');
      const base = this._testingCaptureBasename(capture.path);
      if (this.testingCaptureNameText) {
        this.testingCaptureNameText.setAttribute('value', base ? `Last capture: ${base}` : 'Last capture: unavailable');
      }
    } else {
      this.testingCaptureStatusText.setAttribute('value', 'Stopped');
      this.testingCaptureStatusText.setAttribute('color', '#CFD8DC');
      if (this.testingCaptureNameText) this.testingCaptureNameText.setAttribute('value', '');
    }
    const captureActive = !!(capture && capture.active === true);
    this.setButtonDisabled(this.testingCaptureStartButton, captureActive);
    this.setButtonDisabled(this.testingCaptureStopButton, !captureActive);
    if (this.activeTab === 'testing') this._layoutContent();
  },

  // Diagnostic Capture relay: narrow teleop_capture {enabled} message to the
  // backend. Debug Mode never auto-starts capture; Stop drives the existing
  // recorder through the existing poller.
  onTestingCaptureStartAction: function() {
    if (!this.d1bDiagnosticsEnabled) return;
    try {
      if (window.webSocketManager && typeof window.webSocketManager.sendTeleopCapture === 'function') {
        window.webSocketManager.sendTeleopCapture(true);
      }
    } catch (_) { /* relay must never break the panel */ }
  },

  onTestingCaptureStopAction: function() {
    if (!this.d1bDiagnosticsEnabled) return;
    try {
      if (window.webSocketManager && typeof window.webSocketManager.sendTeleopCapture === 'function') {
        window.webSocketManager.sendTeleopCapture(false);
      }
    } catch (_) { /* relay must never break the panel */ }
  },

  onD1bStartAction: function() {
    if (!this.d1bDiagnosticsEnabled || this.d1bSavePending) return;
    this._setD1bSaveResult('', 'info');
    try {
      const result = window.__telerobotD1B?.start?.();
      this.d1bCaptureRecording = !!(result && result.enabled);
    } catch (_) {
      this.d1bCaptureRecording = false;
    }
    this._updateD1bCaptureUi();
    this._syncInteractiveTargets();
  },

  onD1bStopAction: function() {
    if (!this.d1bDiagnosticsEnabled) return;
    try {
      window.__telerobotD1B?.stop?.();
      this.d1bCaptureRecording = false;
    } catch (_) { /* keep the panel usable if browser capture is unavailable */ }
    this._updateD1bCaptureUi();
    this._syncInteractiveTargets();
  },

  onD1bDownloadAction: function() {
    if (!this.d1bDiagnosticsEnabled) return;
    try { window.__telerobotD1B?.download?.(); } catch (_) { /* one-shot export only */ }
    this._updateD1bCaptureUi();
  },

  onD1bSavePcAction: function() {
    if (!this.d1bDiagnosticsEnabled || this.d1bCaptureRecording || this.d1bSavePending) return;
    const api = window.__telerobotD1B;
    if (typeof api?.saveToPc !== 'function') {
      this._setD1bSaveResult('Save failed · PC upload unavailable', 'error');
      return;
    }
    this.d1bSavePending = true;
    this._setD1bSaveResult('Saving to PC…', 'info');
    this._updateD1bCaptureUi();
    let savePromise;
    try { savePromise = api.saveToPc(); } catch (error) { savePromise = Promise.reject(error); }
    Promise.resolve(savePromise).then(() => {
      this._setD1bSaveResult('Saved to PC', 'success');
    }).catch((error) => {
      const rawMessage = String(error?.message || 'PC save failed');
      const message = /too large|size limit|413/i.test(rawMessage) ? 'Capture too large'
        : /disabled/i.test(rawMessage) ? 'Trace unavailable'
          : /could not save/i.test(rawMessage) ? 'PC write error'
            : rawMessage.replace(/[\\/]/g, '').slice(0, 27);
      this._setD1bSaveResult(`Save failed · ${message}`, 'error');
    }).finally(() => {
      this.d1bSavePending = false;
      this._updateD1bCaptureUi();
      this._syncInteractiveTargets();
    });
  },

  _setD1bSaveResult: function(message, state) {
    if (!this.d1bSaveResultText) return;
    this.d1bSaveResultText.setAttribute('value', message);
    const color = state === 'success' ? '#A5D6A7' : state === 'error' ? '#FF8A80' : '#CFD8DC';
    this.d1bSaveResultText.setAttribute('color', color);
    // A result arriving while the Testing tab is open changes the wrapped
    // line count, so re-seat the testing rows (layout only, no text change).
    if (this.activeTab === 'testing') this._layoutContent();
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
    // Defensive fallback: the Debug flag is injected per page load (no live
    // toggle exists). Never lay out the Testing tab while the flag reads
    // off; fall back to General.
    if (!this.d1bDiagnosticsEnabled && this.activeTab === 'testing') {
      this.activeTab = 'general';
    }
    this.testingOpen = false;
    this.d1bOpen = false;
    if (this.activeTab === 'testing' && this.d1bDiagnosticsEnabled && this.testingGroup) {
      // Testing peer-tab vertical layout (Quest-readable, worst-case
      // reserved). Order top-to-bottom: tab strip (0.225, bottom 0.192) ->
      // divider (0.172) -> Testing title (0.135, top 0.155) -> Teleop Trace
      // (title/status/save[2 lines]/4 buttons @0.070/help) -> Teleop
      // Performance (title/status/9 two-column rows @0.032) -> Diagnostic
      // Capture (title/status/name[1+ lines]/2 buttons @0.070/footer help).
      // Every dynamic text reserves its wrapped lines (save 2 fixed,
      // statuses/names/helps actual); section gaps are 0.06 edge-to-edge
      // and button cadence is the Control-proven 0.070. The panel grows via
      // _fitPanelToContent: no scrolling, shrinking, or hiding.
      this.keypadGroup?.setAttribute('visible', false);
      this.mappingGroup?.setAttribute('visible', false);
      this.precisionStatusText?.setAttribute('visible', false);
      this.testingGroup.setAttribute('visible', true);
      const wrapCount = 42;
      const lineH = 0.040;
      const textHalf = 0.020;
      const buttonHalf = 0.033;
      const buttonStep = 0.070;
      const sectionGap = 0.060;
      const edgeGap = 0.020;
      const titleStatusStep = 0.055;
      const metricPitch = this.testingPerfMetricPitch || 0.032;
      const metricHalf = this.testingPerfMetricHalf || 0.012;
      const textLines = (value, wrap) => {
        const w = wrap || wrapCount;
        const text = String(value == null ? '' : value);
        if (!text) return 0;
        return Math.max(1, Math.ceil(text.length / w));
      };
      const traceStatusLines = Math.max(1, textLines(this.d1bStatusText?.getAttribute('value')));
      const traceHelpLines = Math.max(1, textLines(this.d1bHelpText?.getAttribute('value')));
      const perfStatusLines = Math.max(1, textLines(this.testingPerfStatusText?.getAttribute('value')));
      const capStatusLines = Math.max(1, textLines(this.testingCaptureStatusText?.getAttribute('value')));
      const capNameValue = this.testingCaptureNameText?.getAttribute('value');
      const capNameLines = capNameValue ? Math.max(1, textLines(capNameValue)) : 1;
      const capHelpLines = Math.max(1, textLines(this.testingCaptureHelpText?.getAttribute('value')));
      // Save-result always reserves 2 lines worst case (empty or short
      // still occupies the block so buttons never shift under it).
      const saveReserved = 2;
      // TOP: title clearly below the tab band (tab bottom 0.192, title top
      // 0.155 = 0.037 visible gap) with the mapping-style divider between.
      const titleY = 0.135;
      this.testingTitleText?.setAttribute('position', `0 ${titleY} 0.018`);
      this.testingDivider?.setAttribute('position', '0 0.172 0.015');
      // TELEOP TRACE section.
      const titleBottom = titleY - textHalf;
      const traceTitleY = titleBottom - sectionGap - textHalf;
      this.d1bTitleText?.setAttribute('position', `0 ${traceTitleY} 0.018`);
      const traceStatusY = traceTitleY - titleStatusStep;
      this.d1bStatusText?.setAttribute('position', `0 ${traceStatusY} 0.018`);
      const traceStatusBottom = traceStatusY - (traceStatusLines - 1) * lineH - textHalf;
      const saveTopY = traceStatusBottom - edgeGap - textHalf;
      this.d1bSaveResultText?.setAttribute('position', `0 ${saveTopY} 0.018`);
      const saveBottom = saveTopY - (saveReserved - 1) * lineH - textHalf;
      const traceStartY = saveBottom - edgeGap - buttonHalf;
      this.d1bStartButton?.setAttribute('position', `0 ${traceStartY} 0.015`);
      this.d1bStopButton?.setAttribute('position', `0 ${traceStartY - buttonStep} 0.015`);
      this.d1bSavePcButton?.setAttribute('position', `0 ${traceStartY - 2 * buttonStep} 0.015`);
      this.d1bDownloadButton?.setAttribute('position', `0 ${traceStartY - 3 * buttonStep} 0.015`);
      const lastTraceBtnY = traceStartY - 3 * buttonStep;
      const traceHelpTopY = (lastTraceBtnY - buttonHalf) - edgeGap - textHalf;
      this.d1bHelpText?.setAttribute('position', `0 ${traceHelpTopY} 0.018`);
      const traceHelpBottom = traceHelpTopY - (traceHelpLines - 1) * lineH - textHalf;
      // TELEOP PERFORMANCE section: title, status, 9 two-column rows.
      const perfLabelY = traceHelpBottom - sectionGap - textHalf;
      this.testingPerfLabel?.setAttribute('position', `0 ${perfLabelY} 0.018`);
      const perfStatusY = perfLabelY - titleStatusStep;
      this.testingPerfStatusText?.setAttribute('position', `0 ${perfStatusY} 0.018`);
      const perfStatusBottom = perfStatusY - (perfStatusLines - 1) * lineH - textHalf;
      const firstRowY = perfStatusBottom - edgeGap - metricHalf;
      const metricKeys = this.testingPerfMetricKeys || [];
      metricKeys.forEach((key, index) => {
        const rowY = firstRowY - index * metricPitch;
        this.testingPerfRowLabels?.[key]?.setAttribute('position', `-0.30 ${rowY} 0.018`);
        this.testingPerfRowValues?.[key]?.setAttribute('position', `0.30 ${rowY} 0.018`);
      });
      const lastRowY = firstRowY - Math.max(0, metricKeys.length - 1) * metricPitch;
      const lastRowBottom = lastRowY - metricHalf;
      // DIAGNOSTIC CAPTURE section.
      const capLabelY = lastRowBottom - sectionGap - textHalf;
      this.testingCaptureLabel?.setAttribute('position', `0 ${capLabelY} 0.018`);
      const capStatusY = capLabelY - titleStatusStep;
      this.testingCaptureStatusText?.setAttribute('position', `0 ${capStatusY} 0.018`);
      const capStatusBottom = capStatusY - (capStatusLines - 1) * lineH - textHalf;
      const capNameTopY = capStatusBottom - edgeGap - textHalf;
      this.testingCaptureNameText?.setAttribute('position', `0 ${capNameTopY} 0.018`);
      const capNameBottom = capNameTopY - (capNameLines - 1) * lineH - textHalf;
      const capStartY = capNameBottom - edgeGap - buttonHalf;
      this.testingCaptureStartButton?.setAttribute('position', `0 ${capStartY} 0.015`);
      this.testingCaptureStopButton?.setAttribute('position', `0 ${capStartY - buttonStep} 0.015`);
      const lastCapBtnY = capStartY - buttonStep;
      const capHelpTopY = (lastCapBtnY - buttonHalf) - edgeGap - textHalf;
      this.testingCaptureHelpText?.setAttribute('position', `0 ${capHelpTopY} 0.018`);
      const capHelpBottom = capHelpTopY - (capHelpLines - 1) * lineH - textHalf;
      const bottom = capHelpBottom - this.layout.bottomPadding;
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
      this.customHelpLine1?.setAttribute('visible', false);
      this.customHelpLine2?.setAttribute('visible', false);
      this.customHelpLine3?.setAttribute('visible', false);
      this.precisionStatusText?.setAttribute('visible', false);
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
      // The Custom Controller Mapping modal replaces every tab's content
      // without reserving space for the hidden Control rows underneath. The
      // active tab is left untouched so the back row (or a tab tap) restores
      // the exact previous geometry. The tab strip stays visible above the
      // sub-page with a divider + clear vertical gap before the mapping
      // title (tabs 0.225, divider 0.14, title 0.08). The 6 input rows use
      // the existing full-width row height at the standard rowStep cadence,
      // so every target stays comfortable with no paging: the fitted panel
      // simply grows downward (inputs from 0.015, warning one step below
      // the last row, status / Apply / back after).
      this.controlGroup?.setAttribute('visible', false);
      this.generalGroup?.setAttribute('visible', false);
      this.recordingGroup?.setAttribute('visible', false);
      this.customHelpLine1?.setAttribute('visible', false);
      this.customHelpLine2?.setAttribute('visible', false);
      this.customHelpLine3?.setAttribute('visible', false);
      this.keypadGroup?.setAttribute('visible', false);
      this.precisionStatusText?.setAttribute('visible', false);
      this.mappingGroup.setAttribute('visible', true);
      if (this.mappingDivider) this.mappingDivider.setAttribute('position', '0 0.14 0.015');
      if (this.mappingTitleText) this.mappingTitleText.setAttribute('position', '0 0.08 0.015');
      // The 6 input rows start at the top input seat at the standard
      // cadence, then the warning line, the status line, Apply, and the back
      // row. All 6 rows stay visible in every draft (Custom and preset).
      // Warning/status wrap at the shared 38-char count, so Apply/Back seat
      // below the ACTUAL last text row (comfortable 0.08 gaps) instead of
      // fixed rows a wrapped multi-line string would collide with.
      // Single-line content keeps the exact seats (divider 0.14, title 0.08,
      // inputs from 0.015, warning -0.465, status -0.545, Apply -0.625,
      // back at -0.705).
      const mappingInputStartY = 0.015;
      const mappingVisibleInputs = (this.mappingInputOrder || []).slice();
      let mappingRowIndex = 0;
      (this.mappingInputOrder || []).forEach((input) => {
        const button = this.mappingButtonByInput && this.mappingButtonByInput[input];
        if (!button) return;
        button.setAttribute('visible', true);
        button.setAttribute('position', `0 ${mappingInputStartY - mappingRowIndex * this.layout.rowStep} 0.015`);
        mappingRowIndex += 1;
      });
      const mappingRowCount = Math.max(1, mappingVisibleInputs.length);
      const lastMappingRowY = mappingInputStartY - (mappingRowCount - 1) * this.layout.rowStep;
      const mappingWrapCount = 38;
      const mappingTextLines = (value) => {
        const text = String(value || '');
        if (!text) return 0;
        return Math.max(1, Math.ceil(text.length / mappingWrapCount));
      };
      const mappingNoticeValue = this._mappingWarningText();
      const mappingNoticeLines = mappingTextLines(mappingNoticeValue);
      let mappingStatusValue = '';
      try {
        mappingStatusValue = (this._mappingStatusLine() || {}).value || '';
      } catch (_) { mappingStatusValue = ''; }
      const mappingStatusLines = Math.max(1, mappingTextLines(mappingStatusValue));
      const mappingLineH = 0.040;
      const mappingGap = 0.08;
      let mappingCursor = lastMappingRowY - mappingGap;
      if (this.mappingNoticeText) {
        this.mappingNoticeText.setAttribute('position', `0 ${mappingCursor} 0.015`);
      }
      mappingCursor -= (mappingNoticeLines > 0 ? (mappingNoticeLines - 1) * mappingLineH : 0) + mappingGap;
      if (this.mappingStatusText) {
        this.mappingStatusText.setAttribute('position', `0 ${mappingCursor} 0.015`);
      }
      mappingCursor -= (mappingStatusLines - 1) * mappingLineH + mappingGap;
      if (this.mappingApplyButton) this.mappingApplyButton.setAttribute('position', `0 ${mappingCursor} 0.015`);
      mappingCursor -= mappingGap;
      if (this.mappingBackButton) this.mappingBackButton.setAttribute('position', `0 ${mappingCursor} 0.015`);
      const bottom = mappingCursor - this.layout.buttonHeight / 2 - this.layout.bottomPadding;
      // Same top-edge-anchored fit as the tab paths.
      this._fitPanelToContent(bottom);
      return;
    }
    this.keypadGroup?.setAttribute('visible', false);
    this.mappingGroup?.setAttribute('visible', false);
    this.testingGroup?.setAttribute('visible', this.activeTab === 'testing');
    this.statusIndicator?.setAttribute('visible', true);
    this.statusText?.setAttribute('visible', true);
    this.tabControlButton?.setAttribute('visible', true);
    this.tabGeneralButton?.setAttribute('visible', true);
    this.tabRecordingButton?.setAttribute('visible', true);
    this.tabTestingButton?.setAttribute('visible', true);
    // Restore tab-group visibility without switching tabs (keypad close path).
    {
      const allowed = this.d1bDiagnosticsEnabled
        ? ['control', 'general', 'recording', 'testing']
        : ['control', 'general', 'recording'];
      if (allowed.includes(this.activeTab)) {
        this.controlGroup?.setAttribute('visible', this.activeTab === 'control');
        this.generalGroup?.setAttribute('visible', this.activeTab === 'general');
        this.recordingGroup?.setAttribute('visible', this.activeTab === 'recording');
        this.testingGroup?.setAttribute('visible', this.activeTab === 'testing');
      }
    }
    // B7 requirement 13, visible+disabled convention: the Trigger row stays
    // in the layout while visible on the Control tab and is greyed/disabled
    // (never a raycast target) while its context excludes it — a non-analog
    // effective mapping for Trigger. Grip Speed keeps the established hidden
    // convention. The Control Scheme row itself is always visible, and the
    // mapping sub-page nav row is the single mapping entry, always visible
    // on the Control tab (hidden on every other tab like the other rows).
    // Unified clamps: the single Movement Clamps row is always visible on
    // Control; BOTH custom rows show while the unified mode is Custom
    // (either field Custom covers a legacy split), hidden otherwise.
    // Stored custom values are retained while hidden.
    const showBothCustom = this.jointClampMode === 'Custom' || this.endEffectorClampMode === 'Custom';
    const controlVisible = [
      this.scaleButton,
      this.triggerModeButton,
      this.smoothingButton,
      this.gripSpeedRowVisible ? this.gripSpeedButton : null,
      this.wristRollRowVisible ? this.wristRollSpeedButton : null,
      this.naturalWristArcButton,
      this.movementClampsButton,
      showBothCustom ? this.jointCustomButton : null,
      showBothCustom ? this.endEffectorCustomButton : null,
      this.controlSchemeButton,
      this.mappingNavButton
    ].filter(Boolean);
    this.triggerModeButton?.setAttribute('visible', this.activeTab === 'control');
    this.naturalWristArcButton?.setAttribute('visible', this.activeTab === 'control');
    this.mappingNavButton?.setAttribute('visible', this.activeTab === 'control');
    // Natural Arc owns a full-width vertical row now.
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
    // Natural Arc takes one full-width row at the compact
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
    // ONE shared Custom reference block seated after the last Control
    // row. It takes no space when no Custom row is shown, and the Custom
    // buttons themselves keep their exact packed positions. The seat is the
    // same whether one or both Custom rows show (no per-source stacking).
    // Half-height-aware seating: help1 clears the last (button) row by one
    // edgeGap, help lines step at a 0.044 pitch (0.004 edge gap), and the
    // precision line below clears help3 by one edgeGap. With buttonHalf
    // 0.033 / textHalf 0.020 / edgeGap 0.020: help1 = lastY - 0.073 and
    // precision = help3 - 0.060.
    const showCustomHelp = this.activeTab === 'control'
      && (this.jointClampMode === 'Custom' || this.endEffectorClampMode === 'Custom');
    this.customHelpLine1?.setAttribute('visible', showCustomHelp);
    this.customHelpLine2?.setAttribute('visible', showCustomHelp);
    this.customHelpLine3?.setAttribute('visible', showCustomHelp);
    if (showCustomHelp) {
      // The compact control rows use the reclaimed seat immediately above the
      // help block; move the shared block up with it so its final glyph keeps
      // the established 0.02 m lower margin.
      const buttonHalf = 0.033;
      const textHalf = 0.020;
      const edgeGap = 0.020;
      const helpPitch = 0.044;
      let helpY = lastY - buttonHalf - edgeGap - textHalf;
      for (const line of [this.customHelpLine1, this.customHelpLine2, this.customHelpLine3]) {
        line.setAttribute('position', `0 ${helpY} 0.015`);
        helpY -= helpPitch;
      }
      // Seat the cursor one textHalf + edgeGap below help3 so the shared
      // precision line below lands exactly on help3 - 0.060.
      bottom = helpY + helpPitch - textHalf - edgeGap;
    }
    // E1 precision status: one compact line anchored below whatever the
    // tab already seated (Custom help block or the last row) on the
    // Control tab only; other tabs are untouched and keep their exact
    // geometry.
    const showPrecision = this.activeTab === 'control';
    try {
      this.precisionStatusText?.setAttribute('visible', showPrecision);
    } catch (_) { /* display must never break layout */ }
    if (showPrecision && this.precisionStatusText) {
      const precisionY = bottom - 0.020;
      try {
        this.precisionStatusText.setAttribute('position', `0 ${precisionY} 0.015`);
      } catch (_) { /* display must never break layout */ }
      bottom = precisionY - 0.020 - this.layout.bottomPadding;
    }
    // Top-edge-anchored shared fit: the root top edge stays at topAnchor
    // and the bottom edge extends downward, so compact tabs share the 0.84
    // footprint.
    const panelHeight = this._fitPanelToContent(bottom);
    // Keep the Recording status in the gap between the tab strip and first
    // action row (tabs bottom at 0.192, first button top at 0.103).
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
    // While a mapping send is pending, the scheme row, the nav row, and
    // the mapping rows stay non-targets (their disabled bit is set by the
    // pending begin/end helpers); Apply/Back keep working so the modal can
    // always be committed or closed.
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
    // Explicitly clear every hidden modal target on exit. Hidden A-Frame
    // entities can otherwise retain a stale clickable class until the next
    // modal open.
    (this.mappingRowButtons || []).forEach((button) => set(button, false));
    set(this.mappingApplyButton, false);
    set(this.mappingBackButton, false);
    if (this.keypadOpen) {
      // Modal exclusivity: every panel button outside the modal loses its
      // raycast class (with the existing stale-hover/press clearing) and
      // only the modal keys stay targets. Other panels' components are
      // untouched. The tab strip loses its targets while the keypad is open.
      (this.controlRows || []).forEach((button) => set(button, false));
      (this.generalRows || []).forEach((button) => set(button, false));
      (this.recordingRows || []).forEach((button) => set(button, false));
      (this.testingRows || []).forEach((button) => set(button, false));
      set(this.tabControlButton, false);
      set(this.tabGeneralButton, false);
      set(this.tabRecordingButton, false);
      set(this.tabTestingButton, false);
      (this.keypadButtons || []).forEach((button) => set(button, true));
      this._refreshRaycasters();
      applyPlan();
      return;
    }
    if (this.mappingOpen) {
      // Modal exclusivity with live tabs: the 6 mapping rows, Apply (while
      // the draft is valid), and the back row stay raycast targets while the
      // sub-page is open, AND the tabs stay interactive so tapping one
      // discards the draft and switches immediately (see _setActiveTab).
      // Everything else loses its raycast class.
      (this.controlRows || []).forEach((button) => set(button, false));
      (this.generalRows || []).forEach((button) => set(button, false));
      (this.recordingRows || []).forEach((button) => set(button, false));
      (this.testingRows || []).forEach((button) => set(button, false));
      set(this.tabControlButton, true);
      set(this.tabGeneralButton, true);
      set(this.tabRecordingButton, true);
      set(this.tabTestingButton, this.d1bDiagnosticsEnabled === true);
      (this.keypadButtons || []).forEach((button) => set(button, false));
      // Draft edits never enter the pending state, so the rows stay live
      // for multi-tap editing; an in-flight Apply send still freezes the
      // rows (Apply/back keep working).
      (this.mappingInputOrder || []).forEach((input) => {
        const button = this.mappingButtonByInput && this.mappingButtonByInput[input];
        if (button) set(button, !mappingSendPending);
      });
      set(this.mappingApplyButton, !mappingSendPending && this._mappingDraftValidation().valid);
      set(this.mappingBackButton, true);
      this._refreshRaycasters();
      applyPlan();
      return;
    }
    const controlActive = this.activeTab === 'control';
    const generalActive = this.activeTab === 'general';
    const recordingActive = this.activeTab === 'recording';
    const testingActive = this.activeTab === 'testing' && this.d1bDiagnosticsEnabled === true;
    (this.controlRows || []).forEach((button) => {
      // Custom rows and the requirement-13 contextual rows (Trigger, Grip
      // Speed) are raycastable only while visible; every other Control row
      // is always visible on its tab. A context-excluded but visible row
      // (Trigger without analog) stays a non-target through its disabled
      // bit below.
      const visibilityGated = button === this.jointCustomButton || button === this.endEffectorCustomButton
        || button === this.triggerModeButton || button === this.gripSpeedButton
        || button === this.wristRollSpeedButton;
      const customVisible = !visibilityGated
        || (button.getAttribute('visible') !== false && button.getAttribute('visible') !== 'false');
      // A disabled row is never raycastable, mirroring the
      // general/recording loops below, so a tab round-trip cannot re-arm it.
      const component = button.components && button.components['vr-button'];
      set(button, controlActive && customVisible && !(component && component.data && component.data.disabled));
    });
    (this.generalRows || []).forEach((button) => {
      const component = button.components && button.components['vr-button'];
      set(button, generalActive && !(component && component.data && component.data.disabled));
    });
    (this.recordingRows || []).forEach((button) => {
      const component = button.components && button.components['vr-button'];
      set(button, recordingActive && !(component && component.data && component.data.disabled));
    });
    (this.testingRows || []).forEach((button) => {
      const component = button && button.components && button.components['vr-button'];
      set(button, testingActive && !(component && component.data && component.data.disabled));
    });
    // The tab strip stays reachable in normal mode (it must be re-armed
    // after modal exclusivity removed it), while the hidden keypad keys and
    // mapping controls are never raycast targets outside their modals.
    set(this.tabControlButton, true);
    set(this.tabGeneralButton, true);
    set(this.tabRecordingButton, true);
    set(this.tabTestingButton, this.d1bDiagnosticsEnabled === true);
    (this.keypadButtons || []).forEach((button) => set(button, false));
    (this.mappingRowButtons || []).forEach((button) => set(button, false));
    set(this.mappingApplyButton, false);
    set(this.mappingBackButton, false);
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
    setText(this.wristRollSpeedButton, `Wrist Roll Speed: ${this.wristRollSpeedMode}`);
    setText(this.naturalWristArcButton, `Natural Arc: ${this.naturalWristArc}`);
    setText(this.movementClampsButton, `Movement Clamps: ${this._movementClampDisplay()}`);
    setText(this.jointCustomButton, `Joint Custom: ${this.jointCustomDeg} ${Number(this.jointCustomDeg) === 1 ? 'degree' : 'degrees'}`);
    setText(this.endEffectorCustomButton, `EE Custom: ${this.endEffectorCustomMm} mm`);
    // Unified Custom: BOTH custom rows show while the unified mode is Custom
    // (either field Custom covers a legacy joint!=EE split); otherwise both
    // hide. Changing away never deletes the stored values.
    {
      const showBothCustom = this.jointClampMode === 'Custom' || this.endEffectorClampMode === 'Custom';
      this.jointCustomButton?.setAttribute('visible', showBothCustom);
      this.endEffectorCustomButton?.setAttribute('visible', showBothCustom);
    }
    setText(this.controlSchemeButton, `Control Scheme: ${this.controlScheme}`);
    // Sub-page nav row: constant label, visible on the Control tab only. It
    // is the single mapping navigation entry (the old Custom-only Edit
    // Mapping row is removed).
    setText(this.mappingNavButton, 'Custom Controller Mapping  >');
    this.mappingNavButton?.setAttribute('visible', this.activeTab === 'control');
    // B7 requirement 13: contextual Control rows from the resolver's
    // EFFECTIVE mapping (Standard fallback included). The Trigger row stays
    // visible while a non-analog map is effective but is disabled
    // (greyed, non-interactive); Grip Speed keeps the hidden convention. A
    // context-excluded row keeps its stored value and keeps sending
    // normally; only visibility/disabled state (layout here, raycast in
    // _syncInteractiveTargets) changes.
    {
      const effective = this._effectiveControlBindings() || {};
      let hasAnalog = false;
      let hasGripperMotion = false;
      let hasWristRollMotion = false;
      for (const key of Object.keys(effective)) {
        if (effective[key] === 'gripper_analog') hasAnalog = true;
        if (effective[key] === 'gripper_analog' || effective[key] === 'gripper_open'
          || effective[key] === 'gripper_close') hasGripperMotion = true;
        // E1: the wrist roll speed row mirrors the grip-speed hidden
        // convention over the roll actions (analog or digital).
        if (effective[key] === 'wrist_roll_analog' || effective[key] === 'wrist_roll_left'
          || effective[key] === 'wrist_roll_right') hasWristRollMotion = true;
      }
      this.triggerRowVisible = hasAnalog;
      this.gripSpeedRowVisible = hasGripperMotion;
      this.wristRollRowVisible = hasWristRollMotion;
      this.triggerModeButton?.setAttribute('visible', this.activeTab === 'control');
      this.setButtonDisabled(this.triggerModeButton, !hasAnalog);
      this.gripSpeedButton?.setAttribute('visible', hasGripperMotion);
      this.wristRollSpeedButton?.setAttribute('visible', hasWristRollMotion);
    }
    // E1 precision status follows the shared resolver level on every
    // control refresh (the broadcast updates it between refreshes).
    try {
      this._refreshPrecisionFromBindings();
    } catch (_) { /* display must never break control refresh */ }
    this._updateMappingUi();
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
    // E1.3: speed keys ride the same partial-packet rule — included only
    // after hydration or an explicit user change of that key this session,
    // so a pre-hydration send can never clobber stored speeds with defaults.
    // The manager omits undefined fields, so the packet shape is unchanged
    // until the gate opens.
    const gripperSpeed = (this.gripperSpeedDirty || this.runtimeSettingsHydrated)
      ? this.gripperSpeedMode : undefined;
    const wristRollSpeed = (this.wristRollSpeedDirty || this.runtimeSettingsHydrated)
      ? this.wristRollSpeedMode : undefined;
    window.webSocketManager.sendRuntimeSettings(
      this.workspaceScale,
      this.gripperTriggerMode,
      this.motionSmoothing,
      gripperSpeed,
      clamps,
      this.naturalWristArc,
      mapping.scheme,
      mapping.bindings,
      wristRollSpeed
    );
  },

  // ONE shared Movement Clamps cycle (canonical order Off, Low, Medium,
  // High, Custom). Mirrors the desktop cycleSharedClamp policy exactly: a
  // joint!=EE split renders as display-only Mixed (never sent) and the first
  // press from Mixed resolves BOTH fields to Medium, the repository fresh
  // default, so a legacy split can never loosen clamps to Off; later presses
  // continue the canonical order from Medium.
  _movementClampDisplay: function() {
    return this.jointClampMode === this.endEffectorClampMode ? this.jointClampMode : 'Mixed';
  },

  onMovementClampsButtonAction: function() {
    const order = this.jointClampModes;
    const current = this._movementClampDisplay();
    let next;
    if (current === 'Mixed') {
      next = 'Medium';
    } else {
      const base = current || order[0];
      const index = order.indexOf(base);
      next = index < 0 ? order[0] : order[(index + 1) % order.length];
    }
    this.jointClampMode = next;
    this.endEffectorClampMode = next;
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
    // E1 3-way cycle: Slow -> Normal -> Fast -> Slow (was Normal/Slow).
    // Offline guard (same shape as the Natural Arc button): while
    // disconnected the click is ignored — never mutating the effective
    // selection or the display, with no offline queue and no persistence
    // write (the send below no-ops offline).
    if (!window.webSocketManager || !window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; gripper speed not changed');
      return;
    }
    const modes = ['Slow', 'Normal', 'Fast'];
    const currentIndex = modes.indexOf(this.gripperSpeedMode);
    this.gripperSpeedMode = modes[(currentIndex + 1) % modes.length];
    // E1.3: an intentional change arms the pre-hydration send gate for this
    // key (see sendCurrentRuntimeSettings).
    this.gripperSpeedDirty = true;

    const buttonComponent = this.gripSpeedButton.components['vr-button'];
    if (buttonComponent) {
      buttonComponent.setText(`Grip Speed: ${this.gripperSpeedMode}`);
      const colors = { Slow: '#FF5722', Normal: '#009688', Fast: '#2E7D32' };
      buttonComponent.setColor(colors[this.gripperSpeedMode] || '#009688');
    }

    this.sendCurrentRuntimeSettings();
  },

  onWristRollSpeedButtonAction: function(event) {
    // E1 universal wrist roll speed: same 3-way cycle as grip speed.
    // Offline guard (same shape as the Natural Arc button): while
    // disconnected the click is ignored — never mutating the effective
    // selection or the display, with no offline queue and no persistence
    // write (the send below no-ops offline).
    if (!window.webSocketManager || !window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; wrist roll speed not changed');
      return;
    }
    const modes = ['Slow', 'Normal', 'Fast'];
    const currentIndex = modes.indexOf(this.wristRollSpeedMode);
    this.wristRollSpeedMode = modes[(currentIndex + 1) % modes.length];
    // E1.3: an intentional change arms the pre-hydration send gate for this
    // key (see sendCurrentRuntimeSettings).
    this.wristRollSpeedDirty = true;

    const buttonComponent = this.wristRollSpeedButton.components['vr-button'];
    if (buttonComponent) {
      buttonComponent.setText(`Wrist Roll Speed: ${this.wristRollSpeedMode}`);
      const colors = { Slow: '#FF5722', Normal: '#00897B', Fast: '#2E7D32' };
      buttonComponent.setColor(colors[this.wristRollSpeedMode] || '#00897B');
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
      face_primary: 'precision_toggle', face_secondary: 'none',
      thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog'
    };
  },

  // E1 precision display (compact status only, never a setting). Reads
  // the shared resolver level when available; otherwise keeps the last
  // broadcast value.
  _refreshPrecisionFromBindings: function() {
    try {
      const lib = this._bindingsLib();
      if (lib && typeof lib.isPrecisionActive === 'function') {
        this.precisionActive = lib.isPrecisionActive() === true;
      }
    } catch (_) { /* display keeps its last value */ }
    this._updatePrecisionText();
  },

  _updatePrecisionText: function() {
    try {
      if (!this.precisionStatusText) return;
      const active = this.precisionActive === true;
      if (typeof this.precisionStatusText.setAttribute === 'function') {
        this.precisionStatusText.setAttribute('value', active ? 'Precision: ON' : 'Precision: OFF');
        this.precisionStatusText.setAttribute('color', active ? '#69F0AE' : '#B0BEC5');
      }
    } catch (_) { /* display must never break control refresh */ }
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

  // Compatibility probe against the production table (never a second
  // table). Without the bindings.js rules only none is provably
  // compatible — Custom validation already fails closed there too.
  _actionCompatibleWithInput: function(input, action) {
    const lib = this._bindingsLib();
    if (lib && typeof lib.isCompatible === 'function') {
      try {
        return lib.isCompatible(input, action);
      } catch (_) { /* fall through to the table/raw check below */ }
    }
    if (lib && lib.COMPATIBILITY && Array.isArray(lib.COMPATIBILITY[input])) {
      return lib.COMPATIBILITY[input].indexOf(action) !== -1;
    }
    return action === 'none';
  },

  // Sanitize a staged Custom SEND under the production compatibility table
  // (scheme-row path only: switching schemes outside the editor sends
  // immediately, so the staged packet is validated before it leaves).
  // Draft editing (open-seed, in-editor scheme switches, row taps) NEVER
  // sanitizes: drafts are seeded verbatim and validation reports problems.
  // Duplicate analog holders are LEGAL (warning-only, arbitrated at runtime
  // by the resolver) and are never cleared here: only compatibility and the
  // exactly-one-engage repair apply.
  _sanitizeDraftBindingsForCustom: function(bindings) {
    if (!bindings || typeof bindings !== 'object') return 0;
    let reset = 0;
    const order = this.mappingInputOrder || [];
    for (const input of order) {
      if (!this._actionCompatibleWithInput(input, bindings[input])) {
        bindings[input] = 'none';
        reset += 1;
      }
    }
    // Engage-capable rows in display order, derived from the production
    // compatibility table (never a second table).
    const lib = this._bindingsLib();
    let capable = null;
    if (lib && lib.COMPATIBILITY) {
      capable = order.filter((input) => Array.isArray(lib.COMPATIBILITY[input])
        && lib.COMPATIBILITY[input].indexOf('engage') !== -1);
    }
    if (!capable || !capable.length) {
      capable = ['grip', 'trigger', 'face_primary', 'face_secondary']
        .filter((input) => order.indexOf(input) !== -1);
    }
    let holder = null;
    for (const input of order) {
      if (bindings[input] !== 'engage') continue;
      if (holder === null && capable.indexOf(input) !== -1) holder = input;
      else {
        bindings[input] = 'none';
        reset += 1;
      }
    }
    if (holder === null && capable.length) {
      bindings[capable[0]] = 'engage';
      reset += 1;
    }
    return reset;
  },

  _mappingInputLabel: function(input) {
    if (this.mappingInputLabels && this.mappingInputLabels[input] !== undefined) {
      return this.mappingInputLabels[input];
    }
    return String(input);
  },

  // Draft input currently holding engage in mapping display order, or null.
  // Clutch is an ordinary action on eligible rows: at most one row holds it
  // in a valid draft (validation enforces exactly one).
  _draftEngageHolder: function() {
    const bindings = this._mappingDraft && this._mappingDraft.bindings;
    if (!bindings || typeof bindings !== 'object') return null;
    const order = this.mappingInputOrder || [];
    for (const input of order) {
      if (bindings[input] === 'engage') return input;
    }
    return null;
  },

  _mappingActionLabel: function(action) {
    if (this.mappingActionLabels && this.mappingActionLabels[action] !== undefined) {
      return this.mappingActionLabels[action];
    }
    return String(action);
  },

  // Authoritative-display helpers: the displayed scheme/bindings are only
  // ever written from state/ack. A committed Apply stages a change, sends
  // it, and parks it in controlMappingPending (disabling the scheme row,
  // the nav row, and the mapping rows) until the matching authoritative
  // broadcast arrives. Draft edits never enter this state.
  _mappingPendingTargets: function() {
    // All 6 mapping rows are pending targets in every draft.
    const rowButtons = (this.mappingInputOrder || [])
      .map((input) => (this.mappingButtonByInput && this.mappingButtonByInput[input]) || null)
      .filter((button) => !!button);
    return [this.controlSchemeButton,
      this.mappingNavButton,
      ...rowButtons,
      this.mappingApplyButton, this.mappingBackButton];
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
      // No applied flash on this path: nothing was confirmed.
      this.controlMappingUnconfirmed = true;
      this._endMappingPending(false);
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

  _endMappingPending: function(showAppliedFlash) {
    // Ends an in-flight mapping send and re-enables the rows on the
    // still-authoritative display. When the ending send is a confirmed
    // mapping-apply (authoritative state/ack match, never the watchdog or a
    // connection drop), the closed mapping status briefly reads
    // "Mapping applied".
    const wasApply = !!(this.controlMappingPending
      && this.controlMappingPending.origin === 'mapping-apply');
    this._clearMappingPendingTimer();
    this.controlMappingPending = null;
    if (showAppliedFlash && wasApply && !this.controlMappingUnconfirmed) {
      this._mappingAppliedFlash = true;
      if (this._mappingAppliedFlashTimer) clearTimeout(this._mappingAppliedFlashTimer);
      this._mappingAppliedFlashTimer = setTimeout(() => {
        this._mappingAppliedFlashTimer = null;
        this._mappingAppliedFlash = false;
        if (!this.mappingOpen) {
          try {
            this._updateMappingUi();
          } catch (_) { /* flash expiry is best-effort */ }
        }
      }, 3000);
    }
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
    // touching the authoritative display and without an applied flash.
    if (!this.controlMappingPending) return;
    this._endMappingPending(false);
  },

  onControlSchemeButtonAction: function(event) {
    // While the mapping editor is open, a scheme tap mutates ONLY the local
    // draft — it never sends and never sanitizes. The draft (including its
    // scheme) is committed by an explicit Apply; validation reports any
    // problem (including a verbatim-seeded invalid map) instead of
    // auto-repairing it.
    if (this.mappingOpen && this._mappingDraft) {
      const order = ['Standard', 'Alternative', 'Custom'];
      const current = order.indexOf(this._mappingDraft.scheme) !== -1 ? this._mappingDraft.scheme : 'Standard';
      const nextDraft = order[(order.indexOf(current) + 1) % order.length];
      this._mappingDraft.scheme = nextDraft;
      // Re-seat the layout and re-sync the raycast targets exactly like
      // _openMapping does.
      this._updateMappingUi();
      this._layoutContent();
      this._syncInteractiveTargets();
      return;
    }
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
      // overwritten here, so the mapping status stays truthful. The seed is
      // sanitized under the production compatibility table (incompatible
      // actions cleared, exactly one clutch kept; duplicate analog holders
      // are legal and kept — arbitrated at runtime), so the staged send is
      // valid; confirming Custom never
      // auto-opens the editor — only the nav row opens it.
      stagedBindings = stored ? { ...stored } : { ...previousEffective };
      this._sanitizeDraftBindingsForCustom(stagedBindings);
    } else {
      stagedBindings = (this.controlBindings && typeof this.controlBindings === 'object'
        && !Array.isArray(this.controlBindings)) ? { ...this.controlBindings } : undefined;
    }
    const staged = { scheme: next, bindings: stagedBindings };
    // Offline taps must not freeze the rows: the pending state is only
    // entered when a send can actually be in flight. The send below still
    // runs (and warns) as today; the display stays authoritative either way.
    if (window.webSocketManager && window.webSocketManager.isConnected) {
      this._beginMappingPending(staged, 'scheme');
    }
    // Displayed values do NOT flip here: they update when the authoritative
    // state/ack for this send arrives (or the watchdog/connection recovers).
    this.sendCurrentRuntimeSettings(staged);
  },

  onMappingNavAction: function(event) {
    // Control-tab-only entry: a stale emit off the Control tab is already
    // dropped by the clickable guard in _makeButton; this bare return covers
    // direct calls too. Never switches tabs.
    if (this.activeTab !== 'control') return;
    // Sub-page navigation from any scheme: opens the mapping sub-page and
    // seeds the local draft from the effective/applied mapping. Sends
    // nothing (existing draft semantics apply inside).
    this._openMapping();
  },

  _setMappingEditorActive: function(active) {
    // Manager-owned mapping-editor suspension flag (existing modal
    // pattern): the controller-axes sample gate and updateControllerData
    // read it. Keyed on the editor being open, not on the draft.
    try {
      if (typeof window.webSocketManager?.setMappingEditorActive === 'function') {
        window.webSocketManager.setMappingEditorActive(active === true);
      }
    } catch (_) { /* suspension flag is best-effort */ }
    if (active === true) {
      // Synchronously release the current teleop input BEFORE the next
      // packet so a pre-open hold cannot leak a moving frame. Uses the
      // existing per-hand release machinery (resolver force-release +
      // fresh-engage rearm); the sample gate keeps the page suppressed
      // until every exit route below clears the flag.
      try {
        for (const id of ['#right-hand', '#left-hand']) {
          const el = (typeof document !== 'undefined' && document.querySelector)
            ? document.querySelector(id) : null;
          const axes = el && el.components ? el.components['controller-axes'] : null;
          if (axes && typeof axes._forceControlRelease === 'function') {
            axes._forceControlRelease('mapping-editor-open');
          }
        }
      } catch (_) { /* release must never break opening the editor */ }
    }
  },

  _openMapping: function() {
    // Control-tab-only entry (bare return; never switches tabs).
    if (this.activeTab !== 'control') return;
    if (this.keypadOpen) return;
    this.mappingOpen = true;
    // Suspend robot teleoperation for the duration of the sub-page (every
    // scheme, every clutch): release now, neutralize, require a fresh
    // Clutch press after ANY exit route.
    this._setMappingEditorActive(true);
    // Seed the panel-local draft VERBATIM from the currently
    // EFFECTIVE/applied mapping: the authoritative scheme plus, per input,
    // the stored value when it is a string and the effective value
    // otherwise — so the editor always opens with complete rows showing
    // exactly what is applied (all 6 rows in every draft; the stored
    // bindings always keep all 6 keys). No sanitization, no auto-repair: a
    // legacy/invalid seed stays as-is and validation reports the problem.
    // Row/scheme taps below mutate only this draft; nothing is sent,
    // no pending state is entered, and the resolver is never reconfigured
    // until an explicit Apply commits exactly one packet.
    const effective = this._effectiveControlBindings() || {};
    const stored = (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings)) ? this.controlBindings : null;
    const bindings = {};
    for (const input of (this.mappingInputOrder || [])) {
      bindings[input] = (stored && typeof stored[input] === 'string')
        ? stored[input] : effective[input];
    }
    this._mappingDraft = { scheme: this.controlScheme, bindings };
    this._mappingAppliedFlash = false;
    if (this._mappingAppliedFlashTimer) {
      clearTimeout(this._mappingAppliedFlashTimer);
      this._mappingAppliedFlashTimer = null;
    }
    this._updateMappingUi();
    this._layoutContent();
    this._syncInteractiveTargets();
  },

  onMappingBackAction: function() {
    if (!this.mappingOpen) return;
    this.mappingOpen = false;
    // Back discards the local draft without sending anything: close and
    // refresh from the authoritative applied state only; restores the tab
    // layout and the normal interactive set without changing the active tab.
    // Leaving the editor restores normal input processing but stays
    // released/rearmed: the next motion needs a fresh Clutch press.
    this._setMappingEditorActive(false);
    this._mappingDraft = null;
    this.updateControlControls();
  },

  onMappingApplyAction: function() {
    if (!this.mappingOpen || !this._mappingDraft) return;
    // Never queue a divergent send behind an in-flight one.
    if (this.controlMappingPending) return;
    // Local validation uses the production bindings.js validator — never
    // the resolver, so an incomplete draft cannot warn or fall back.
    const validation = this._validateMappingDraft(this._mappingDraft);
    if (!validation.valid) {
      // Invalid draft: send nothing and stay in the editor. The concise
      // inline reason is already shown by _updateMappingUi.
      this._updateMappingUi();
      return;
    }
    // The submitted shape is the existing sendCurrentRuntimeSettings
    // contract; the pending/ack/watchdog machinery runs exactly once per
    // Apply, so applying while engaged flows through the ack -> resolver
    // setConfig path (force-release/re-arm) with no new motion semantics.
    const staged = { scheme: this._mappingDraft.scheme, bindings: { ...this._mappingDraft.bindings } };
    const connected = !!(window.webSocketManager && window.webSocketManager.isConnected);
    if (connected) {
      this.mappingOpen = false;
      this._mappingDraft = null;
      // Apply commits and closes the editor: restore normal input
      // processing (the ack -> setConfig path force-releases/re-arms, so a
      // held Clutch still needs a fresh press before motion).
      this._setMappingEditorActive(false);
      this._beginMappingPending(staged, 'mapping-apply');
      this.updateControlControls();
    }
    // Offline the send below warns/drops as today and enters no pending
    // state; the draft is kept so the user can retry instead of losing it.
    this.sendCurrentRuntimeSettings(staged);
  },

  _validateMappingDraft: function(draft) {
    const target = draft || this._mappingDraft;
    if (!target) return { valid: true, errors: [] };
    // Only Custom carries user bindings; the presets are always valid and
    // need no rules metadata.
    if (target.scheme !== 'Custom') return { valid: true, errors: [] };
    // Fail closed: without the bindings.js rules a Custom draft cannot be
    // proven valid (treating it as valid would send an unchecked map).
    const lib = this._bindingsLib();
    if (lib && typeof lib.validateBindings === 'function') {
      try {
        return lib.validateBindings(target.bindings);
      } catch (_) { /* fall through to invalid below */ }
    }
    return {
      valid: false,
      errors: [{ input: 'custom', message: 'mapping rules unavailable — reconnect/refresh' }],
    };
  },

  _mappingDraftDirty: function() {
    // True when the local draft differs from the authoritative applied
    // mapping (scheme or any row), i.e. there is something to Apply.
    if (!this.mappingOpen || !this._mappingDraft) return false;
    if (this._mappingDraft.scheme !== this.controlScheme) return true;
    const stored = (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings)) ? this.controlBindings : null;
    const reference = stored || this._effectiveControlBindings() || {};
    for (const input of (this.mappingInputOrder || [])) {
      if (this._mappingDraft.bindings[input] !== reference[input]) return true;
    }
    return false;
  },

  onMappingInputAction: function(input) {
    if (!this.mappingOpen || !this._mappingDraft) return;
    if ((this.mappingInputOrder || []).indexOf(input) === -1) return;
    const base = this._mappingDraft.bindings;
    // NON-DESTRUCTIVE cycling: the tap sets ONLY the tapped row to the next
    // entry of its full production compatibility list (engage is an ordinary
    // action on eligible rows). No other row ever changes: no auto-transfer,
    // no clearing, no notice. The draft may transiently hold zero or
    // multiple Clutches; validation then shows the blocking reason and
    // disables Apply until the draft holds exactly one.
    const options = this._compatibleActionsFor(input);
    const list = options.length ? options : ['none'];
    const current = base[input];
    const at = list.indexOf(current);
    // A value outside the table (e.g. a corrupt stored draft) steps to the
    // first compatible entry instead of sticking on the invalid one.
    const next = at !== -1 ? list[(at + 1) % list.length] : list[0];
    base[input] = next;
    // Draft-only edit: refresh the row labels, send nothing, enter no
    // pending state. updateControlControls is intentionally NOT called, so
    // the gripper context rows keep deriving from the EFFECTIVE applied
    // mapping until Apply commits.
    this._updateMappingUi();
    this._syncInteractiveTargets();
  },

  // Short, panel-safe rendering of ONE production validation error using
  // human-readable input/action labels — never raw ids. Production
  // validation (bindings.js) remains the source of truth; this only renders
  // it for the 0.7912 text plane. Exactly-one-engage is the only hard rule:
  // zero holders ask for a Clutch, multiple holders name the conflict.
  _mappingShortReason: function(error) {
    const message = (error && error.message) ? String(error.message) : '';
    if (!message) return 'invalid mapping';
    const engageCount = /exactly one input must map to engage, found (\d+)/i.exec(message);
    if (engageCount) {
      return Number(engageCount[1]) === 0
        ? 'Choose one Clutch before applying'
        : 'Clutch is assigned to multiple controls';
    }
    if (/mapping rules unavailable/i.test(message)) return 'Mapping rules unavailable';
    const compat = /action (\S+) is not compatible with input (\S+)/.exec(message);
    if (compat) return `${this._mappingInputLabel(compat[2])} cannot use ${this._mappingActionLabel(compat[1])}`;
    const missing = /missing input: (\S+)/.exec(message);
    if (missing) return `Missing control: ${this._mappingInputLabel(missing[1])}`;
    const unknown = /unknown (input|action):?\s?(\S+)?/.exec(message);
    if (unknown) {
      if (unknown[1] === 'input') return `Unknown control: ${unknown[2] || 'mapping'}`;
      return `${this._mappingInputLabel((error && error.input) || '')} cannot use ${unknown[2] || 'that action'}`;
    }
    if (/bindings must be a plain object/i.test(message)) return 'invalid mapping';
    return message.length > 64 ? `${message.slice(0, 63)}…` : message;
  },

  // Local draft validation through the production bindings.js validator
  // (never the resolver, so an incomplete draft cannot warn or fall back).
  _mappingDraftValidation: function() {
    return this._validateMappingDraft(this._mappingDraft);
  },

  // Amber NON-BLOCKING warnings computed from the draft (Apply stays
  // enabled): (a) any non-Clutch, non-None action held by 2+ inputs, and
  // (b) a mixed analog+button pairing of the same function. Complementary
  // digital pairs alone (Open+Close, Roll Left+Roll Right) never warn.
  _mappingDraftWarnings: function() {
    const draft = this._mappingDraft;
    if (!this.mappingOpen || !draft || !draft.bindings
      || typeof draft.bindings !== 'object') return [];
    const bindings = draft.bindings;
    const order = this.mappingInputOrder || [];
    const warnings = [];
    const byAction = {};
    for (const input of order) {
      const action = bindings[input];
      if (!action || action === 'none' || action === 'engage') continue;
      if (!byAction[action]) byAction[action] = [];
      byAction[action].push(input);
    }
    for (const action of Object.keys(byAction)) {
      if (byAction[action].length >= 2) {
        warnings.push(`Warning: ${this._mappingActionLabel(action)} is mapped to multiple controls`);
      }
    }
    const holdsAny = (actions) => {
      for (const input of order) {
        if (actions.indexOf(bindings[input]) !== -1) return true;
      }
      return false;
    };
    if (holdsAny(['gripper_analog']) && holdsAny(['gripper_open', 'gripper_close'])) {
      warnings.push('Warning: Gripper has both analog and button controls');
    }
    if (holdsAny(['wrist_roll_analog']) && holdsAny(['wrist_roll_left', 'wrist_roll_right'])) {
      warnings.push('Warning: Wrist Roll has both analog and button controls');
    }
    return warnings;
  },

  // One concise warning line for the amber notice row: joined when short,
  // otherwise the first warning plus a (+N more) count. Never truncated
  // mid-token beyond the shared wrap; the layout seats Apply/Back below the
  // actual wrapped lines.
  _mappingWarningText: function() {
    const warnings = this._mappingDraftWarnings();
    if (!warnings.length) return '';
    const joined = warnings.join(' · ');
    if (joined.length <= 80) return joined;
    return `${warnings[0]} (+${warnings.length - 1} more)`;
  },

  // Single source for the mapping status line ({value, color}), shared by
  // _updateMappingUi and the mapping branch of _layoutContent (which needs
  // the wrapped line count to seat Apply/Back). Status model (mapping page):
  // quiet ("No unsaved changes") when the draft matches the applied state,
  // "Unsaved changes — Apply to save" for a dirty valid draft, the blocking
  // reason in red while the draft is invalid (Apply disabled), amber
  // warnings on the separate notice line (Apply stays enabled), and a brief
  // "Mapping applied" after a confirmed Apply. No internal ids, no scheme
  // narration, no serialized state: concise human-readable lines only.
  _mappingStatusLine: function() {
    if (this.controlMappingUnconfirmed) {
      return {
        value: 'Mapping change not confirmed — verify the displayed values',
        color: '#EF9A9A',
      };
    }
    const stored = (this.controlBindings && typeof this.controlBindings === 'object'
      && !Array.isArray(this.controlBindings)) ? this.controlBindings : undefined;
    // No stored draft (never hydrated, never edited): nothing to validate,
    // so skip the resolver — this also keeps the fallback warn quiet until a
    // real draft exists.
    const result = stored ? this._mappingResolverResult(stored) : { fallback: false };
    if (this.mappingOpen && this._mappingDraft) {
      // Editor status reflects the LOCAL draft, validated with the
      // production bindings.js validator (never the resolver, so editing
      // cannot warn or fall back). An invalid draft names the blocking
      // reason and is never sent; a dirty valid draft prompts Apply; a
      // pristine draft is quiet.
      const validation = this._mappingDraftValidation();
      if (!validation.valid) {
        const errors = validation.errors || [];
        let value = this._mappingShortReason(errors[0]);
        if (errors.length > 1) value += ` (+${errors.length - 1} more)`;
        return { value, color: '#EF9A9A' };
      }
      if (this._mappingDraftDirty()) {
        return { value: 'Unsaved changes — Apply to save', color: '#FFE082' };
      }
      if (result.fallback) {
        return { value: 'Mapping invalid - Standard fallback active', color: '#EF9A9A' };
      }
      return { value: 'No unsaved changes', color: '#b0bec5' };
    }
    if (this._mappingAppliedFlash) {
      return { value: 'Mapping applied', color: '#A5D6A7' };
    }
    if (result.fallback) {
      return { value: 'Mapping invalid - Standard fallback active', color: '#EF9A9A' };
    }
    return { value: 'Custom mapping active', color: '#b0bec5' };
  },

  _updateMappingUi: function() {
    if (!this.mappingGroup) return;
    // While the editor is open the rows show the LOCAL draft; otherwise
    // they show the authoritative applied mapping. Whichever row holds
    // engage reads "<base> — Clutch" (no action suffix); every other row
    // reads "<base>: <action>". All 6 rows stay visible in every draft.
    const draft = (this.mappingOpen && this._mappingDraft)
      ? this._mappingDraft.bindings
      : this._mappingDraftBindings();
    const holder = (this.mappingOpen && this._mappingDraft) ? this._draftEngageHolder() : null;
    (this.mappingInputOrder || []).forEach((input) => {
      const button = this.mappingButtonByInput && this.mappingButtonByInput[input];
      if (!button) return;
      if (this.mappingOpen) button.setAttribute('visible', true);
      const component = button && button.components && button.components['vr-button'];
      if (component) {
        const base = this._mappingInputLabel(input);
        component.setText(input === holder
          ? `${base} — Clutch`
          : `${base}: ${this._mappingActionLabel(draft[input])}`);
      }
    });
    // Amber non-blocking warnings (duplicates, mixed analog+button); Apply
    // stays enabled while only warnings are present.
    if (this.mappingNoticeText) {
      const notice = this._mappingWarningText();
      this.mappingNoticeText.setAttribute('value', notice);
      this.mappingNoticeText.setAttribute('visible', notice !== '');
    }
    if (this.mappingStatusText) {
      const status = this._mappingStatusLine();
      this.mappingStatusText.setAttribute('value', status.value);
      this.mappingStatusText.setAttribute('color', status.color);
    }
    // Apply is disabled (greyed, non-interactive) while the open draft is
    // invalid; mapping rows stay live so the draft can be repaired. Outside
    // the editor Apply is never a target.
    if (this.mappingApplyButton) {
      const invalid = !!(this.mappingOpen && this._mappingDraft
        && !this._mappingDraftValidation().valid);
      this.setButtonDisabled(this.mappingApplyButton, invalid);
    }
  },

  onNaturalWristArcButtonAction: function(event) {
    // Refuse to toggle while disconnected: sendCurrentRuntimeSettings drops
    // the packet when there is no connection, and mutating the state anyway
    // would leave the control advertising a mode that was never delivered
    // (same guard shape as the reset action).
    if (!window.webSocketManager || !window.webSocketManager.isConnected) {
      console.warn('⚠️ WebSocket not connected; natural wrist arc not changed');
      return;
    }
    const next = this.naturalWristArc === 'On' ? 'Off' : 'On';
    this.naturalWristArc = next;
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
    // ... and discards any unapplied local draft: the editor (if open)
    // falls back to showing the authoritative applied mapping, and nothing
    // that was never Applied is ever sent. Any applied flash clears too.
    this._mappingDraft = null;
    this._mappingAppliedFlash = false;
    if (this._mappingAppliedFlashTimer) {
      clearTimeout(this._mappingAppliedFlashTimer);
      this._mappingAppliedFlashTimer = null;
    }
    if (this.mappingOpen) this._updateMappingUi();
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
    this._clearMappingPendingTimer();
    this.controlMappingPending = null;
    this.controlMappingUnconfirmed = false;
    this._mappingDraft = null;
    this._mappingAppliedFlash = false;
    if (this._mappingAppliedFlashTimer) {
      clearTimeout(this._mappingAppliedFlashTimer);
      this._mappingAppliedFlashTimer = null;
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
    if (this.wristRollSpeedButton) {
      removeAction(this.wristRollSpeedButton, this.onWristRollSpeedButtonAction);
    }
    removeAction(this.naturalWristArcButton, this.onNaturalWristArcButtonAction);
    removeAction(this.movementClampsButton, this.onMovementClampsButtonAction);
    removeAction(this.jointCustomButton, this.onJointCustomButtonAction);
    removeAction(this.endEffectorCustomButton, this.onEndEffectorCustomButtonAction);
    removeAction(this.controlSchemeButton, this.onControlSchemeButtonAction);
    removeAction(this.mappingNavButton, this.onMappingNavAction);
    (this.mappingRowButtons || []).forEach((button) => {
      if (button) button.removeEventListener('button-action', button._websocketPanelActionHandler);
    });
    if (this.mappingApplyButton) {
      this.mappingApplyButton.removeEventListener('button-action',
        this.mappingApplyButton._websocketPanelActionHandler || this.onMappingApplyAction);
    }
    if (this.mappingBackButton) {
      this.mappingBackButton.removeEventListener('button-action',
        this.mappingBackButton._websocketPanelActionHandler || this.onMappingBackAction);
    }
    this.mappingOpen = false;
    if (typeof window.webSocketManager?.setMappingEditorActive === 'function') {
      try { window.webSocketManager.setMappingEditorActive(false); } catch (_) { /* teardown */ }
    }
    removeAction(this.tabTestingButton, this.onTestingTabAction);
    this.testingOpen = false;
    this.d1bOpen = false;
    removeAction(this.d1bStartButton, this.onD1bStartAction);
    removeAction(this.d1bStopButton, this.onD1bStopAction);
    removeAction(this.d1bSavePcButton, this.onD1bSavePcAction);
    removeAction(this.d1bDownloadButton, this.onD1bDownloadAction);
    removeAction(this.testingCaptureStartButton, this.onTestingCaptureStartAction);
    removeAction(this.testingCaptureStopButton, this.onTestingCaptureStopAction);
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
    removeAction(this.tabTestingButton, this.onTestingTabAction);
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
    try {
      if (this._onTeleopTelemetryEvent) {
        window.removeEventListener('telerobot-teleop-telemetry', this._onTeleopTelemetryEvent);
      }
    } catch (_) { /* teardown */ }
    this._onTeleopTelemetryEvent = null;
    this.teleopTelemetry = null;
    this.teleopTelemetryHasSample = false;
    window.removeEventListener('telerobot-ar-unsupported', this.onArUnsupported);
    window.removeEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    // E1 precision display teardown (best-effort; never breaks remove).
    try {
      if (typeof this._precisionUnsubscribe === 'function') this._precisionUnsubscribe();
    } catch (_) { /* teardown */ }
    this._precisionUnsubscribe = null;
    try {
      if (this._onPrecisionChangeEvent) {
        window.removeEventListener('telerobot-precision-change', this._onPrecisionChangeEvent);
      }
    } catch (_) { /* teardown */ }
    this._onPrecisionChangeEvent = null;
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
