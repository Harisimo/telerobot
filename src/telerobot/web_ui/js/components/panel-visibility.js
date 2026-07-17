/**
 * Small, always-available window visibility panel.
 * Hidden windows can always be restored from here.
 */
AFRAME.registerComponent('panel-visibility', {
  schema: {
    width: { type: 'number', default: 0.5 },
    height: { type: 'number', default: 0.38 },
    position: { type: 'vec3', default: { x: 1.5, y: 0.75, z: -1.5 } }
  },

  init: function() {
    this.onCameraToggle = this.onCameraToggle.bind(this);
    this.onTerminalToggle = this.onTerminalToggle.bind(this);
    this.cameraVisible = this.loadCameraVisibility();
    this.terminalVisible = this.loadVisibility('telerobot.terminalPanelVisible');
    this.createPanel();
    this.applyCameraVisibility();
    this.applyTerminalVisibility();
  },

  loadCameraVisibility: function() {
    return this.loadVisibility('telerobot.cameraPanelVisible');
  },

  loadVisibility: function(key) {
    try {
      return window.localStorage.getItem(key) !== 'false';
    } catch (_error) {
      return true;
    }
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
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', 'smoothing: 0.05');
    this.panel.setAttribute(
      'grabbable',
      window.panelsLocked
        ? 'startButtons: none; endButtons: none'
        : 'startButtons: triggerdown; endButtons: triggerup'
    );

    const title = document.createElement('a-text');
    title.setAttribute('value', 'Windows');
    title.setAttribute('align', 'center');
    title.setAttribute('position', `0 ${height * 0.28} 0.015`);
    title.setAttribute('width', width * 1.5);
    title.setAttribute('color', '#ffffff');
    this.panel.appendChild(title);

    this.cameraButton = document.createElement('a-entity');
    this.cameraButton.setAttribute('vr-button', {
      width: width * 0.72,
      height: height * 0.28,
      color: '#455A64',
      hoverColor: '#607D8B',
      pressedColor: '#263238',
      text: this.cameraVisible ? 'Hide Cameras' : 'Show Cameras',
      textWidth: width * 1.5
    });
    this.cameraButton.setAttribute('position', `0 ${height * 0.02} 0.015`);
    this.cameraButton.addEventListener('button-action', this.onCameraToggle);
    this.panel.appendChild(this.cameraButton);

    this.terminalButton = document.createElement('a-entity');
    this.terminalButton.setAttribute('vr-button', {
      width: width * 0.72,
      height: height * 0.19,
      color: '#455A64',
      hoverColor: '#607D8B',
      pressedColor: '#263238',
      text: this.terminalVisible ? 'Hide Terminal' : 'Show Terminal',
      textWidth: width * 1.5
    });
    this.terminalButton.setAttribute('position', `0 ${-height * 0.25} 0.015`);
    this.terminalButton.addEventListener('button-action', this.onTerminalToggle);
    this.panel.appendChild(this.terminalButton);

    this.el.appendChild(this.panel);
    if (!window._panelElements) window._panelElements = [];
    window._panelElements.push(this.panel);
  },

  applyCameraVisibility: function() {
    const cameraContainer = document.querySelector('#panel-container');
    if (cameraContainer) {
      cameraContainer.setAttribute('visible', this.cameraVisible);
    }
    const button = this.cameraButton && this.cameraButton.components['vr-button'];
    if (button) {
      button.setText(this.cameraVisible ? 'Hide Cameras' : 'Show Cameras');
    }
  },

  onCameraToggle: function() {
    this.cameraVisible = !this.cameraVisible;
    try {
      window.localStorage.setItem(
        'telerobot.cameraPanelVisible',
        String(this.cameraVisible)
      );
    } catch (_error) {
      // Storage is optional; visibility still works for the current session.
    }
    this.applyCameraVisibility();
  },

  applyTerminalVisibility: function() {
    const terminal = document.querySelector('#terminal-panel');
    if (terminal) terminal.setAttribute('visible', this.terminalVisible);
    const button = this.terminalButton && this.terminalButton.components['vr-button'];
    if (button) {
      button.setText(this.terminalVisible ? 'Hide Terminal' : 'Show Terminal');
    }
  },

  onTerminalToggle: function() {
    this.terminalVisible = !this.terminalVisible;
    try {
      window.localStorage.setItem(
        'telerobot.terminalPanelVisible',
        String(this.terminalVisible)
      );
    } catch (_error) {
      // Storage is optional; visibility still works for the current session.
    }
    this.applyTerminalVisibility();
  },

  remove: function() {
    if (this.cameraButton) {
      this.cameraButton.removeEventListener('button-action', this.onCameraToggle);
    }
    if (this.terminalButton) {
      this.terminalButton.removeEventListener('button-action', this.onTerminalToggle);
    }
    if (this.panel && this.panel.parentNode) {
      this.panel.parentNode.removeChild(this.panel);
    }
  }
});
