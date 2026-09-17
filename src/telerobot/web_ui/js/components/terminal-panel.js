/** Read-only mirror of the filtered TeLeRobot activity log. */
AFRAME.registerComponent('terminal-panel', {
  schema: {
    width: { type: 'number', default: 0.82 },
    height: { type: 'number', default: 0.8 },
    position: { type: 'vec3', default: { x: 1.35, y: 1.5, z: -1.5 } }
  },

  init: function() {
    this.revision = -1;
    this.onPanelGrabStart = this.onPanelGrabStart.bind(this);
    this.onPanelGrabEnd = this.onPanelGrabEnd.bind(this);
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
    this.panel.setAttribute('opacity', '1');
    this.panel.setAttribute('transparent', 'false');
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', 'smoothing: 0.05');
    this.panel.setAttribute(
      'grabbable',
      window.panelsLocked
        ? 'startButtons: none; endButtons: none'
        : 'startButtons: triggerdown; endButtons: triggerup'
    );

    const title = document.createElement('a-text');
    title.setAttribute('value', 'TeLeRobot Activity');
    title.setAttribute('align', 'center');
    title.setAttribute('position', `0 ${height * 0.43} 0.015`);
    title.setAttribute('width', width * 1.25);
    title.setAttribute('color', '#ffffff');
    this.panel.appendChild(title);

    this.text = document.createElement('a-text');
    this.text.setAttribute('value', 'Waiting for TeLeRobot activity...');
    this.text.setAttribute('align', 'left');
    this.text.setAttribute('anchor', 'center');
    this.text.setAttribute('baseline', 'top');
    this.text.setAttribute('position', `0 ${height * 0.32} 0.015`);
    this.text.setAttribute('width', width * 0.92);
    this.text.setAttribute('wrap-count', '48');
    this.text.setAttribute('color', '#d7e3ee');
    this.panel.appendChild(this.text);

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

  refresh: async function() {
    try {
      const response = await fetch('/api/control-terminal', { cache: 'no-store' });
      if (!response.ok) return;
      const data = await response.json();
      if (data.revision === this.revision || !Array.isArray(data.lines)) return;
      this.revision = data.revision;
      const fitted = this.fitLines(data.lines, 48, 14);
      this.text.setAttribute(
        'value',
        fitted || 'Waiting for TeLeRobot activity...'
      );
    } catch (_error) {
      // The next poll will recover when the server is available again.
    }
  },

  fitLines: function(lines, columns, maxRows) {
    const rows = [];
    lines.slice(-20).forEach((value) => {
      let remaining = String(value || '');
      if (!remaining) {
        rows.push('');
        return;
      }
      while (remaining.length > columns) {
        let splitAt = remaining.lastIndexOf(' ', columns);
        if (splitAt < Math.floor(columns * 0.55)) splitAt = columns;
        rows.push(remaining.slice(0, splitAt));
        remaining = remaining.slice(splitAt).trimStart();
      }
      rows.push(remaining);
    });
    return rows.slice(-maxRows).join('\n');
  },

  remove: function() {
    if (this.timer) window.clearInterval(this.timer);
    try {
      if (this.panel) {
        this.panel.removeEventListener('grab-start', this.onPanelGrabStart);
        this.panel.removeEventListener('grab-end', this.onPanelGrabEnd);
      }
    } catch (_) { /* listener removal is best-effort */ }
    if (this.panel && this.panel.parentNode) {
      this.panel.parentNode.removeChild(this.panel);
    }
  }
});
