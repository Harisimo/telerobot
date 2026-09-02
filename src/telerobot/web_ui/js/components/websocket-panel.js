/**
 * WebSocket Panel Component
 * Creates a UI panel showing WebSocket connection status with connect/disconnect button
 */
AFRAME.registerComponent('websocket-panel', {
  schema: {
    width: { type: 'number', default: 0.5 },
    height: { type: 'number', default: 0.95 },
    position: { type: 'vec3', default: { x: -1.5, y: 1.2, z: -1.5 } }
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
    
    // Bind methods
    this.onConnectButtonAction = this.onConnectButtonAction.bind(this);
    this.onConnectButtonPress = this.onConnectButtonPress.bind(this);
    this.onScaleButtonAction = this.onScaleButtonAction.bind(this);
    this.onTriggerModeButtonAction = this.onTriggerModeButtonAction.bind(this);
    this.onSmoothingButtonAction = this.onSmoothingButtonAction.bind(this);
    this.onGripSpeedButtonAction = this.onGripSpeedButtonAction.bind(this);
    this.onResetButtonAction = this.onResetButtonAction.bind(this);
    this.onPassthroughButtonAction = this.onPassthroughButtonAction.bind(this);
    this.onLockButtonAction = this.onLockButtonAction.bind(this);
    this.onCameraVisibilityToggle = this.onCameraVisibilityToggle.bind(this);
    this.onTerminalVisibilityToggle = this.onTerminalVisibilityToggle.bind(this);
    this.onCameraRefresh = this.onCameraRefresh.bind(this);
    this.onConnectionChange = this.onConnectionChange.bind(this);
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
    }
  },

  createPanel: function() {
    const { width, height, position } = this.data;
    
    // Main panel container - use a-box for raycaster hit detection (draggable)
    this.panel = document.createElement('a-box');
    this.panel.setAttribute('class', 'draggable');
    this.panel.setAttribute('position', `${position.x} ${position.y} ${position.z}`);
    this.panel.setAttribute('width', width);
    this.panel.setAttribute('height', height);
    this.panel.setAttribute('depth', '0.02');
    this.panel.setAttribute('color', '#1a1a2e');
    this.panel.setAttribute('opacity', '0.9');
    if (window.panelsLocked) {
      this.panel.setAttribute('grabbable', 'startButtons: none; endButtons: none');
    } else {
      this.panel.setAttribute('grabbable', 'startButtons: triggerdown; endButtons: triggerup');
    }
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', 'smoothing: 0.05');
    
    // Title
    const title = document.createElement('a-text');
    title.setAttribute('value', 'WebSocket');
    title.setAttribute('align', 'center');
    title.setAttribute('position', `0 ${height * 0.39} 0.015`);
    title.setAttribute('width', width * 1.5);
    title.setAttribute('color', '#ffffff');
    this.panel.appendChild(title);
    
    // Status indicator (circle)
    this.statusIndicator = document.createElement('a-circle');
    this.statusIndicator.setAttribute('radius', '0.02');
    this.statusIndicator.setAttribute('position', `${-width * 0.3} ${height * 0.27} 0.015`);
    this.statusIndicator.setAttribute('color', '#ff4444'); // Red = disconnected
    this.panel.appendChild(this.statusIndicator);
    
    // Status text
    this.statusText = document.createElement('a-text');
    this.statusText.setAttribute('value', 'Disconnected');
    this.statusText.setAttribute('align', 'left');
    this.statusText.setAttribute('position', `${-width * 0.2} ${height * 0.27} 0.015`);
    this.statusText.setAttribute('width', width * 1.2);
    this.statusText.setAttribute('color', '#cccccc');
    this.panel.appendChild(this.statusText);
    
    // Connect/Disconnect button using vr-button component
    this.connectButton = document.createElement('a-entity');
    this.connectButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#4CAF50',
      hoverColor: '#66BB6A',
      pressedColor: '#2E7D32',
      text: 'Connect',
      textWidth: width * 1.5
    });
    this.connectButton.setAttribute('position', `0 ${height * 0.20} 0.015`);
    
    // Listen for button action event
    this.connectButton.addEventListener('button-action', this.onConnectButtonAction);
    this.connectButton.addEventListener('button-press', this.onConnectButtonPress);
    
    this.panel.appendChild(this.connectButton);

    // Workspace scale toggle button
    this.scaleButton = document.createElement('a-entity');
    this.scaleButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#3F51B5',
      hoverColor: '#5C6BC0',
      pressedColor: '#283593',
      text: 'Scale: 1:1',
      textWidth: width * 1.5
    });
    this.scaleButton.setAttribute('position', `0 ${height * 0.09} 0.015`);
    this.scaleButton.addEventListener('button-action', this.onScaleButtonAction);
    this.panel.appendChild(this.scaleButton);

    // Gripper trigger mode toggle button
    this.triggerModeButton = document.createElement('a-entity');
    this.triggerModeButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#E91E63',
      hoverColor: '#BA68C8',
      pressedColor: '#6A1B9A',
      text: 'Trigger: Open',
      textWidth: width * 1.5
    });
    this.triggerModeButton.setAttribute('position', `0 ${-height * 0.02} 0.015`);
    this.triggerModeButton.addEventListener('button-action', this.onTriggerModeButtonAction);
    this.panel.appendChild(this.triggerModeButton);

    // Motion smoothing preset toggle button
    this.smoothingButton = document.createElement('a-entity');
    this.smoothingButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#2196F3',
      hoverColor: '#26C6DA',
      pressedColor: '#00838F',
      text: 'Smooth: Balanced',
      textWidth: width * 1.5
    });
    this.smoothingButton.setAttribute('position', `0 ${-height * 0.13} 0.015`);
    this.smoothingButton.addEventListener('button-action', this.onSmoothingButtonAction);
    this.panel.appendChild(this.smoothingButton);
    
    // Reset button using vr-button component
    this.resetButton = document.createElement('a-entity');
    this.resetButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#FF9800',
      hoverColor: '#FFB74D',
      pressedColor: '#E65100',
      text: 'Reset: Hold Right Stick',
      textWidth: width * 1.5,
      disabled: true
    });
    this.resetButton.setAttribute('position', `0 ${-height * 0.35} 0.015`);
    
    // Listen for reset button action event
    // Gripper speed mode toggle button
    this.gripSpeedButton = document.createElement('a-entity');
    this.gripSpeedButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#009688',
      hoverColor: '#26A69A',
      pressedColor: '#00695C',
      text: 'Grip Speed: Normal',
      textWidth: width * 1.5
    });
    this.gripSpeedButton.setAttribute('position', `0 ${-height * 0.24} 0.015`);
    this.gripSpeedButton.addEventListener('button-action', this.onGripSpeedButtonAction);
    this.panel.appendChild(this.gripSpeedButton);

    this.resetButton.addEventListener('button-action', this.onResetButtonAction);
    
    this.panel.appendChild(this.resetButton);
    
    // Passthrough toggle button using vr-button component
    this.passthroughButton = document.createElement('a-entity');
    this.passthroughButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#607D8B',
      hoverColor: '#78909C',
      pressedColor: '#455A64',
      text: 'Passthrough: OFF',
      textWidth: width * 1.5
    });
    this.passthroughButton.setAttribute('position', `0 ${-height * 0.46} 0.015`);
    
    // Listen for passthrough button action event
    this.passthroughButton.addEventListener('button-action', this.onPassthroughButtonAction);
    
    this.panel.appendChild(this.passthroughButton);

    // Panel lock toggle button
    this.lockButton = document.createElement('a-entity');
    this.lockButton.setAttribute('vr-button', {
      width: width * 0.7,
      height: height * 0.09,
      color: '#795548',
      hoverColor: '#8D6E63',
      pressedColor: '#4E342E',
      text: 'Panels: Locked',
      textWidth: width * 1.5
    });
    this.lockButton.setAttribute('position', `0 ${-height * 0.57} 0.015`);
    this.lockButton.addEventListener('button-action', this.onLockButtonAction);
    this.panel.appendChild(this.lockButton);

    this.createWindowControls();

    this.el.appendChild(this.panel);
  },

  loadVisibility: function(key) {
    try { return window.localStorage.getItem(key) !== 'false'; }
    catch (_error) { return true; }
  },

  createWindowControls: function() {
    const width = 0.42;
    const height = 0.72;
    this.windowControls = document.createElement('a-box');
    this.windowControls.setAttribute('position', '0.48 0 0');
    this.windowControls.setAttribute('width', width);
    this.windowControls.setAttribute('height', height);
    this.windowControls.setAttribute('depth', '0.02');
    this.windowControls.setAttribute('color', '#263238');
    this.windowControls.setAttribute('opacity', '0.95');

    const title = document.createElement('a-text');
    title.setAttribute('value', 'Display');
    title.setAttribute('align', 'center');
    title.setAttribute('position', '0 0.28 0.015');
    title.setAttribute('width', '0.65');
    this.windowControls.appendChild(title);

    const addButton = (text, y, callback) => {
      const button = document.createElement('a-entity');
      button.setAttribute('vr-button', {
        width: 0.34, height: 0.14, color: '#455A64',
        hoverColor: '#607D8B', pressedColor: '#263238', text, textWidth: 0.7
      });
      button.setAttribute('position', `0 ${y} 0.015`);
      button.addEventListener('button-action', callback);
      this.windowControls.appendChild(button);
      return button;
    };
    this.cameraVisibilityButton = addButton(
      this.cameraVisible ? 'Hide Cameras' : 'Show Cameras', 0.12,
      this.onCameraVisibilityToggle
    );
    this.terminalVisibilityButton = addButton(
      this.terminalVisible ? 'Hide Log' : 'Show Log', -0.06,
      this.onTerminalVisibilityToggle
    );
    this.cameraRefreshButton = addButton('Refresh Cameras', -0.24, this.onCameraRefresh);
    this.panel.appendChild(this.windowControls);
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
      this.gripperSpeedMode
    );
  },

  onScaleButtonAction: function(event) {
    const scales = ['1:1 (Normal)', '2:1 (Delicate)', '5:1 (Surgery)'];
    const currentIndex = scales.indexOf(this.workspaceScale);
    this.workspaceScale = scales[(currentIndex + 1) % scales.length];

    const buttonComponent = this.scaleButton.components['vr-button'];
    if (buttonComponent) {
      const labels = {
        '1:1 (Normal)': ['Scale: 1:1', '#3F51B5'],
        '2:1 (Delicate)': ['Scale: 2:1', '#2196F3'],
        '5:1 (Surgery)': ['Scale: 5:1', '#7B1FA2']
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

  onPassthroughButtonAction: function(event) {
    if (!window.passthroughManager) {
      console.warn('⚠️ Passthrough manager not available');
      return;
    }
    
    const enabled = window.passthroughManager.togglePassthrough();
    console.log(`👁️ Passthrough ${enabled ? 'enabled' : 'disabled'}`);
    
    // Update button text
    const buttonComponent = this.passthroughButton.components['vr-button'];
    if (buttonComponent) {
      buttonComponent.setText(`Passthrough: ${enabled ? 'ON' : 'OFF'}`);
      buttonComponent.setColor(enabled ? '#2196F3' : '#607D8B');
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
  },

  remove: function() {
    if (window.webSocketManager) {
      window.webSocketManager.removeConnectionChangeListener(this.onConnectionChange);
    }
    this.connectButton.removeEventListener('button-action', this.onConnectButtonAction);
    this.connectButton.removeEventListener('button-press', this.onConnectButtonPress);
    if (this.scaleButton) {
      this.scaleButton.removeEventListener('button-action', this.onScaleButtonAction);
    }
    if (this.triggerModeButton) {
      this.triggerModeButton.removeEventListener('button-action', this.onTriggerModeButtonAction);
    }
    if (this.smoothingButton) {
      this.smoothingButton.removeEventListener('button-action', this.onSmoothingButtonAction);
    }
    if (this.gripSpeedButton) {
      this.gripSpeedButton.removeEventListener('button-action', this.onGripSpeedButtonAction);
    }
    // Reset virtual button has no action listener; reset uses thumbstick hold.
    this.passthroughButton.removeEventListener('button-action', this.onPassthroughButtonAction);
    if (this.lockButton) {
      this.lockButton.removeEventListener('button-action', this.onLockButtonAction);
    }
    if (this.cameraVisibilityButton) this.cameraVisibilityButton.removeEventListener('button-action', this.onCameraVisibilityToggle);
    if (this.terminalVisibilityButton) this.terminalVisibilityButton.removeEventListener('button-action', this.onTerminalVisibilityToggle);
    if (this.cameraRefreshButton) this.cameraRefreshButton.removeEventListener('button-action', this.onCameraRefresh);
    
    if (this.panel && this.panel.parentNode) {
      this.panel.parentNode.removeChild(this.panel);
    }
  }
});
