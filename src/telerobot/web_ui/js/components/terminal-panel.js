/** Read-only mirror of the desktop Control Center terminal. */
AFRAME.registerComponent('terminal-panel', {
  schema: {
    width: { type: 'number', default: 1.6 },
    height: { type: 'number', default: 0.75 },
    position: { type: 'vec3', default: { x: 0, y: 0.35, z: -1.5 } }
  },

  init: function() {
    this.revision = -1;
    this.createPanel();
    this.refresh = this.refresh.bind(this);
    this.refresh();
    this.timer = window.setInterval(this.refresh, 750);
  },

  createPanel: function() {
    const { width, height, position } = this.data;
    this.panel = document.createElement('a-box');
    this.panel.setAttribute('class', 'draggable');
    this.panel.setAttribute('position', `${position.x} ${position.y} ${position.z}`);
    this.panel.setAttribute('width', width);
    this.panel.setAttribute('height', height);
    this.panel.setAttribute('depth', '0.02');
    this.panel.setAttribute('color', '#111820');
    this.panel.setAttribute('opacity', '0.94');
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', 'smoothing: 0.05');
    this.panel.setAttribute(
      'grabbable',
      window.panelsLocked
        ? 'startButtons: none; endButtons: none'
        : 'startButtons: triggerdown; endButtons: triggerup'
    );

    const title = document.createElement('a-text');
    title.setAttribute('value', 'Control Center Terminal');
    title.setAttribute('align', 'center');
    title.setAttribute('position', `0 ${height * 0.43} 0.015`);
    title.setAttribute('width', width * 1.25);
    title.setAttribute('color', '#ffffff');
    this.panel.appendChild(title);

    this.text = document.createElement('a-text');
    this.text.setAttribute('value', 'Waiting for Control Center logs...');
    this.text.setAttribute('align', 'left');
    this.text.setAttribute('anchor', 'center');
    this.text.setAttribute('baseline', 'top');
    this.text.setAttribute('position', `0 ${height * 0.32} 0.015`);
    this.text.setAttribute('width', width * 1.82);
    this.text.setAttribute('wrap-count', '100');
    this.text.setAttribute('color', '#d7e3ee');
    this.panel.appendChild(this.text);

    this.el.appendChild(this.panel);
    if (!window._panelElements) window._panelElements = [];
    window._panelElements.push(this.panel);
  },

  refresh: async function() {
    try {
      const response = await fetch('/api/control-terminal', { cache: 'no-store' });
      if (!response.ok) return;
      const data = await response.json();
      if (data.revision === this.revision || !Array.isArray(data.lines)) return;
      this.revision = data.revision;
      const recent = data.lines.slice(-18);
      this.text.setAttribute(
        'value',
        recent.length ? recent.join('\n') : 'Waiting for Control Center logs...'
      );
    } catch (_error) {
      // The next poll will recover when the server is available again.
    }
  },

  remove: function() {
    if (this.timer) window.clearInterval(this.timer);
    if (this.panel && this.panel.parentNode) {
      this.panel.parentNode.removeChild(this.panel);
    }
  }
});
