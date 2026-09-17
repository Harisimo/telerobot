/**
 * Dataset recording controls. Button state follows the backend's authoritative
 * recording lifecycle instead of assuming that an action succeeded.
 */
AFRAME.registerComponent('dataset-panel', {
  schema: {
    width: { type: 'number', default: 0.5 },
    height: { type: 'number', default: 0.62 },
    position: { type: 'vec3', default: { x: 1.5, y: 1.2, z: -1.5 } }
  },

  init: function() {
    this.isCountingDown = false;
    this.countdownTimer = null;
    this.pendingTimer = null;
    this.pendingLabel = '';
    this.pendingExpected = null;
    this.pendingAudioCue = null;
    this.notice = '';
    this.discardConfirmationTimer = null;
    this.discardConfirmation = false;
    if (this.notice === 'press Discard again to confirm') this.notice = '';
    this.backendState = {
      configured: !!(window.telerobotConfig && window.telerobotConfig.datasetConfigured),
      recording: false,
      finalized: false,
      auto_return: true
    };

    this.onRecordAction = this.onRecordAction.bind(this);
    this.onDiscardAction = this.onDiscardAction.bind(this);
    this.onFinalizeAction = this.onFinalizeAction.bind(this);
    this.onConnectionChange = this.onConnectionChange.bind(this);
    this.onDatasetState = this.onDatasetState.bind(this);
    this.onExternalStopRequested = this.onExternalStopRequested.bind(this);
    this.onPanelGrabStart = this.onPanelGrabStart.bind(this);
    this.onPanelGrabEnd = this.onPanelGrabEnd.bind(this);

    this.createPanel();
    if (window.webSocketManager) {
      window.webSocketManager.addConnectionChangeListener(this.onConnectionChange);
      window.webSocketManager.addDatasetStateListener(this.onDatasetState);
    }
    window.addEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    this.refreshUi();
  },

  createButton: function(text, color, hoverColor, pressedColor, y, handler) {
    const button = document.createElement('a-entity');
    button.setAttribute('vr-button', {
      width: this.data.width * 0.72,
      height: this.data.height * 0.105,
      color: color,
      hoverColor: hoverColor,
      pressedColor: pressedColor,
      text: text,
      textWidth: this.data.width * 1.35,
      disabled: true
    });
    button.setAttribute('position', `0 ${y} 0.015`);
    button.addEventListener('button-action', handler);
    this.panel.appendChild(button);
    return button;
  },

  createPanel: function() {
    const { width, height, position } = this.data;
    this.panel = document.createElement('a-box');
    this.panel.setAttribute('class', 'draggable');
    this.panel.setAttribute('position', `${position.x} ${position.y} ${position.z}`);
    this.panel.setAttribute('width', width);
    this.panel.setAttribute('height', height);
    this.panel.setAttribute('depth', '0.02');
    this.panel.setAttribute('color', '#1a1a2e');
    this.panel.setAttribute('opacity', '0.9');
    this.panel.setAttribute(
      'grabbable',
      window.panelsLocked
        ? 'startButtons: none; endButtons: none'
        : 'startButtons: triggerdown; endButtons: triggerup'
    );
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', 'smoothing: 0.05');

    const title = document.createElement('a-text');
    title.setAttribute('value', 'Dataset');
    title.setAttribute('align', 'center');
    title.setAttribute('position', `0 ${height * 0.40} 0.015`);
    title.setAttribute('width', width * 1.5);
    title.setAttribute('color', '#ffffff');
    this.panel.appendChild(title);

    this.statusText = document.createElement('a-text');
    this.statusText.setAttribute('align', 'center');
    this.statusText.setAttribute('position', `0 ${height * 0.24} 0.015`);
    this.statusText.setAttribute('width', width * 2.2);
    this.panel.appendChild(this.statusText);

    this.autoReturnText = document.createElement('a-text');
    this.autoReturnText.setAttribute('align', 'center');
    // Keep this read-only help text below the action controls.  The old
    // position sat in the Start/Stop button's hit area on the compact panel.
    this.autoReturnText.setAttribute('position', `0 ${-height * 0.43} 0.015`);
    this.autoReturnText.setAttribute('width', width * 1.8);
    this.autoReturnText.setAttribute('color', '#b0bec5');
    this.panel.appendChild(this.autoReturnText);

    this.recordButton = this.createButton(
      'Start Recording', '#4CAF50', '#66BB6A', '#2E7D32', height * 0.08,
      this.onRecordAction
    );
    this.discardButton = this.createButton(
      'Discard Episode', '#FB8C00', '#FFA726', '#EF6C00', -height * 0.105,
      this.onDiscardAction
    );
    this.finalizeButton = this.createButton(
      'Finalize Dataset', '#2196F3', '#42A5F5', '#1565C0', -height * 0.29,
      this.onFinalizeAction
    );

    this.el.appendChild(this.panel);
    if (!window._panelElements) window._panelElements = [];
    window._panelElements.push(this.panel);
    // A trigger-drag of the panel must suppress a trigger-engage mapping
    // (the grabbable triggerdown never registers with the vr-button set).
    try {
      this.panel.addEventListener('grab-start', this.onPanelGrabStart);
      this.panel.addEventListener('grab-end', this.onPanelGrabEnd);
    } catch (_) { /* suppression is best-effort */ }
  },

  onPanelGrabStart: function() {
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
  },

  setButtonDisabled: function(button, disabled) {
    const component = button && button.components['vr-button'];
    if (component) component.setDisabled(disabled);
  },

  refreshUi: function() {
    const connected = !!(window.webSocketManager && window.webSocketManager.isConnected);
    const configured = this.backendState.configured;
    const recording = this.backendState.recording;
    const finalized = this.backendState.finalized;
    const pending = !!this.pendingExpected;

    let status = 'not recording';
    let color = '#FFD54F';
    if (!connected) {
      status = 'disconnected';
      color = '#EF9A9A';
    } else if (!configured) {
      status = 'no dataset configured';
      color = '#EF9A9A';
    } else if (finalized) {
      status = 'dataset finalized';
      color = '#90CAF9';
    } else if (this.isCountingDown) {
      status = String(this.countdownValue);
    } else if (pending) {
      status = this.pendingLabel;
      color = '#CE93D8';
    } else if (this.notice) {
      status = this.notice;
      color = '#EF9A9A';
    } else if (recording) {
      status = 'recording';
      color = '#EF5350';
    }
    this.statusText.setAttribute('value', status);
    this.statusText.setAttribute('color', color);
    if (this.autoReturnText) {
      this.autoReturnText.setAttribute(
        'value', `Auto-return: ${this.backendState.auto_return ? 'On' : 'Off'}`
      );
    }

    const usable = connected && configured && !pending && !this.isCountingDown;
    const recordButton = this.recordButton && this.recordButton.components['vr-button'];
    if (recordButton) {
      recordButton.setText(recording ? 'Stop & Save' : 'Start Recording');
      recordButton.setColor(recording ? '#f44336' : '#4CAF50');
    }
    this.setButtonDisabled(this.recordButton, !usable || finalized);
    this.setButtonDisabled(this.discardButton, !usable || !recording || finalized);
    this.setButtonDisabled(this.finalizeButton, !usable || recording || finalized);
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
      this.refreshUi();
    }, 20000);
    this.refreshUi();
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
    const component = this.discardButton && this.discardButton.components['vr-button'];
    if (component) component.setText('Discard Episode');
  },

  failPending: function(error) {
    console.error('Dataset action failed:', error);
    this.clearPending();
    this.pendingAudioCue = null;
    this.notice = 'action not sent';
    this.refreshUi();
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
    if (
      this.pendingExpected &&
      (this.pendingExpected(this.backendState) ||
        !this.backendState.configured || this.backendState.finalized)
    ) {
      this.clearPending();
    }
    this.refreshUi();
  },

  onConnectionChange: function(status) {
    if (status !== 'connected') {
      if (this.countdownTimer) clearInterval(this.countdownTimer);
      this.countdownTimer = null;
      this.isCountingDown = false;
      this.pendingAudioCue = null;
      this.clearPending();
      this.clearDiscardConfirmation();
    } else if (window.webSocketManager) {
      window.webSocketManager.requestDatasetState();
    }
    this.refreshUi();
  },

  onRecordAction: function() {
    if (this.backendState.recording) {
      this.onStopAction();
      return;
    }
    this.onStartAction();
  },

  onStartAction: function() {
    if (this.isCountingDown || this.backendState.recording) return;
    this.isCountingDown = true;
    this.countdownValue = 3;
    window.telerobotRecordingCues?.countdown(this.countdownValue);
    this.refreshUi();
    this.countdownTimer = setInterval(() => {
      this.countdownValue -= 1;
      if (this.countdownValue > 0) {
        window.telerobotRecordingCues?.countdown(this.countdownValue);
        this.refreshUi();
        return;
      }
      clearInterval(this.countdownTimer);
      this.countdownTimer = null;
      this.isCountingDown = false;
      this.pendingAudioCue = 'start';
      this.beginPending('starting...', state => state.recording);
      window.webSocketManager.triggerAction('start_episode')
        .catch(error => this.failPending(error));
    }, 1000);
  },

  onStopAction: function() {
    if (!this.backendState.recording) return;
    this.pendingAudioCue = 'stop';
    this.beginPending(this.backendState.auto_return ? 'saving & resetting...' : 'saving...', state => !state.recording);
    window.webSocketManager.triggerAction('stop_episode')
      .catch(error => this.failPending(error));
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
      const component = this.discardButton.components['vr-button'];
      if (component) component.setText('Confirm Discard');
      this.discardConfirmationTimer = setTimeout(() => {
        this.clearDiscardConfirmation();
        this.notice = '';
        this.refreshUi();
      }, 5000);
      this.refreshUi();
      return;
    }
    this.clearDiscardConfirmation();
    this.beginPending(this.backendState.auto_return ? 'discarding & resetting...' : 'discarding...', state => !state.recording);
    window.webSocketManager.triggerAction('discard_episode')
      .catch(error => this.failPending(error));
  },

  onFinalizeAction: function() {
    if (this.backendState.recording || this.backendState.finalized) return;
    this.beginPending('finalizing...', state => state.finalized);
    window.webSocketManager.triggerAction('save_dataset')
      .catch(error => this.failPending(error));
  },

  remove: function() {
    if (this.countdownTimer) clearInterval(this.countdownTimer);
    this.clearPending();
    this.clearDiscardConfirmation();
    if (window.webSocketManager) {
      window.webSocketManager.removeConnectionChangeListener(this.onConnectionChange);
      window.webSocketManager.removeDatasetStateListener(this.onDatasetState);
    }
    window.removeEventListener('telerobot-recording-stop-requested', this.onExternalStopRequested);
    try {
      if (this.panel) {
        this.panel.removeEventListener('grab-start', this.onPanelGrabStart);
        this.panel.removeEventListener('grab-end', this.onPanelGrabEnd);
      }
    } catch (_) { /* listener removal is best-effort */ }
    this.recordButton.removeEventListener('button-action', this.onRecordAction);
    this.discardButton.removeEventListener('button-action', this.onDiscardAction);
    this.finalizeButton.removeEventListener('button-action', this.onFinalizeAction);
    if (this.panel && this.panel.parentNode) this.panel.parentNode.removeChild(this.panel);
  }
});
