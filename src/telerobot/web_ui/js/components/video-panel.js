/**
 * Video Panel Component
 * Creates a single unified panel containing all camera streams
 * Layout rules:
 * - 1 camera: fills the panel
 * - 2 cameras: "main" on top, other below, equal size
 * - 3+ cameras: "main" on top (full width), others split the bottom row
 */
AFRAME.registerComponent('video-panel', {
  schema: {
    radius: { type: 'number', default: 2 },        // Distance from user
    height: { type: 'number', default: 1.5 },      // Height of panel center
    maxWidth: { type: 'number', default: 1.6 },    // Max panel width
    maxHeight: { type: 'number', default: 1.8 },   // Max panel height
    smoothing: { type: 'number', default: 0.08 },  // Look-at smoothing
    padding: { type: 'number', default: 0.02 },    // Padding between streams
    mainCameraName: { type: 'string', default: 'main' }  // Name of the main camera
  },

  init: async function() {
    this.panel = null;
    this.videoStreams = [];
    this.streamDimensions = {};  // Store video dimensions as they load
    this.streamsReady = 0;
    this.refreshing = false;
    this.lastRefreshAt = 0;
    this.refresh = this.refresh.bind(this);
    this.checkCameraHealth = this.checkCameraHealth.bind(this);
    this.onPanelGrabStart = this.onPanelGrabStart.bind(this);
    this.onPanelGrabEnd = this.onPanelGrabEnd.bind(this);
    
    // Wait for scene to be fully loaded
    if (this.el.sceneEl.hasLoaded) {
      await this.createUnifiedPanel();
    } else {
      this.el.sceneEl.addEventListener('loaded', () => this.createUnifiedPanel());
    }
    this.healthTimer = window.setInterval(this.checkCameraHealth, 2000);
  },

  createUnifiedPanel: async function() {
    const cameras = await WebRTCManager.getCameras();
    console.log('Available cameras:', cameras);

    if (cameras.length === 0) {
      console.log('No cameras available');
      this.createPlaceholderPanel();
      return;
    }

    // Sort cameras: main first, then others
    const sortedCameras = this.sortCameras(cameras);
    this.totalCameras = sortedCameras.length;

    // Create the main panel container
    this.createPanelContainer();

    // Create video streams for each camera
    sortedCameras.forEach((cameraName, index) => {
      this.createVideoStream(cameraName, index);
    });
  },

  /**
   * Sort cameras: "main" first, then cameras containing "left", then others
   */
  sortCameras: function(cameras) {
    const mainName = this.data.mainCameraName.toLowerCase();
    return cameras.sort((a, b) => {
      const aLower = a.toLowerCase();
      const bLower = b.toLowerCase();
      
      const aIsMain = aLower === mainName;
      const bIsMain = bLower === mainName;
      const aIsLeft = aLower.includes('left');
      const bIsLeft = bLower.includes('left');
      
      // Main camera comes first
      if (aIsMain && !bIsMain) return -1;
      if (!aIsMain && bIsMain) return 1;
      
      // Then cameras containing "left"
      if (aIsLeft && !bIsLeft) return -1;
      if (!aIsLeft && bIsLeft) return 1;
      
      return 0;
    });
  },

  createPlaceholderPanel: function() {
    const { radius, height, maxWidth, maxHeight, smoothing } = this.data;

    const panel = document.createElement('a-box');
    panel.setAttribute('class', 'draggable');
    panel.setAttribute('position', `0 ${height} ${-radius}`);
    panel.setAttribute('width', maxWidth);
    panel.setAttribute('height', maxHeight / 2);
    panel.setAttribute('depth', '0.05');
    panel.setAttribute('color', '#333');
    if (window.panelsLocked) {
      panel.setAttribute('grabbable', 'startButtons: none; endButtons: none');
    } else {
      panel.setAttribute('grabbable', 'startButtons: triggerdown; endButtons: triggerup');
    }
    panel.setAttribute('draggable', '');
    panel.setAttribute('shadow', '');
    panel.setAttribute('look-at-headset', `smoothing: ${smoothing}`);

    const text = document.createElement('a-text');
    text.setAttribute('value', 'No cameras available');
    text.setAttribute('align', 'center');
    text.setAttribute('position', '0 0 0.03');
    text.setAttribute('width', '2');
    text.setAttribute('color', '#ffffff');
    panel.appendChild(text);

    this.el.appendChild(panel);
    this._registerPanel(panel);
  },

  createPanelContainer: function() {
    const { radius, height, maxWidth, maxHeight, smoothing } = this.data;

    // Create the unified panel as a box (needs geometry for raycaster to hit)
    this.panel = document.createElement('a-box');
    this.panel.setAttribute('class', 'draggable');
    this.panel.setAttribute('position', `0 ${height} ${-radius}`);
    this.panel.setAttribute('width', maxWidth);
    this.panel.setAttribute('height', maxHeight);
    this.panel.setAttribute('depth', '0.05');
    this.panel.setAttribute('color', '#222');
    this.panel.setAttribute('shadow', '');
    if (window.panelsLocked) {
      this.panel.setAttribute('grabbable', 'startButtons: none; endButtons: none');
    } else {
      this.panel.setAttribute('grabbable', 'startButtons: triggerdown; endButtons: triggerup');
    }
    this.panel.setAttribute('draggable', '');
    this.panel.setAttribute('look-at-headset', `smoothing: ${smoothing}`);
    
    this.el.appendChild(this.panel);
    this._registerPanel(this.panel);
  },

  _registerPanel: function(el) {
    if (!window._panelElements) window._panelElements = [];
    if (window._panelElements.indexOf(el) === -1) {
      window._panelElements.push(el);
    }
    // A trigger-drag of the panel must suppress a trigger-engage mapping
    // (the grabbable triggerdown never registers with the vr-button set).
    try {
      el.addEventListener('grab-start', this.onPanelGrabStart);
      el.addEventListener('grab-end', this.onPanelGrabEnd);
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

  /**
   * Create a video stream element
   */
  createVideoStream: function(cameraName, index) {
    const streamData = {
      cameraName,
      index,
      videoEl: null,
      planeEl: null,
      textEl: null,
      ready: false,
      lastVideoTime: -1,
      stalledChecks: 0,
      width: 640,
      height: 480
    };

    this.videoStreams.push(streamData);

    // Create hidden video element
    const videoEl = document.createElement('video');
    videoEl.id = `video-stream-${index}`;
    videoEl.setAttribute('playsinline', '');
    videoEl.setAttribute('autoplay', '');
    videoEl.muted = true;
    videoEl.style.display = 'none';
    document.body.appendChild(videoEl);
    streamData.videoEl = videoEl;

    // Create placeholder text
    const textEl = document.createElement('a-text');
    textEl.setAttribute('value', `${cameraName}\nConnecting...`);
    textEl.setAttribute('align', 'center');
    textEl.setAttribute('position', '0 0 0.03');
    textEl.setAttribute('width', '1.5');
    textEl.setAttribute('color', '#ffffff');
    this.panel.appendChild(textEl);
    streamData.textEl = textEl;

    console.log(`Creating stream ${index} for camera: ${cameraName}`);

    // Connect to WebRTC stream
    this.connectToStream(streamData);
  },

  connectToStream: async function(streamData) {
    const connected = await WebRTCManager.connectToCamera(streamData.cameraName, streamData.videoEl);

    if (connected) {
      const frameReady = await this.waitForVideoFrame(streamData.videoEl);
      if (frameReady) this.onStreamReady(streamData);
      else streamData.textEl.setAttribute('value', `${streamData.cameraName}\nNo video frames received`);
    } else {
      streamData.textEl.setAttribute('value', `${streamData.cameraName}\nFailed to connect`);
    }
  },

  waitForVideoFrame: function(videoEl, timeoutMs = 5000) {
    return new Promise(resolve => {
      let settled = false;
      let frameCallback = null;
      const finish = ready => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timeout);
        videoEl.removeEventListener('loadeddata', onReady);
        videoEl.removeEventListener('playing', onReady);
        if (frameCallback !== null && videoEl.cancelVideoFrameCallback) {
          videoEl.cancelVideoFrameCallback(frameCallback);
        }
        resolve(ready);
      };
      const onReady = () => finish(videoEl.readyState >= 2 && videoEl.videoWidth > 0);
      const timeout = window.setTimeout(() => finish(false), timeoutMs);
      videoEl.addEventListener('loadeddata', onReady);
      videoEl.addEventListener('playing', onReady);
      if (videoEl.requestVideoFrameCallback) {
        frameCallback = videoEl.requestVideoFrameCallback(() => finish(true));
      }
      if (videoEl.readyState >= 2 && videoEl.videoWidth > 0) onReady();
      else videoEl.play().catch(() => {});
    });
  },

  onStreamReady: function(streamData) {
    if (streamData.ready) return;
    streamData.ready = true;

    // Get video dimensions
    streamData.width = streamData.videoEl.videoWidth || 640;
    streamData.height = streamData.videoEl.videoHeight || 480;

    console.log(`Stream ${streamData.index} (${streamData.cameraName}) ready: ${streamData.width}x${streamData.height}`);

    this.streamsReady++;

    // When all streams are ready, layout the panel
    if (this.streamsReady === this.totalCameras) {
      this.layoutStreams();
    }
  },

  /**
   * Layout all streams within the panel based on the rules
   */
  layoutStreams: function() {
    const { maxWidth, maxHeight, padding } = this.data;
    const numStreams = this.videoStreams.length;

    if (numStreams === 0) return;

    // Get the main stream (first one after sorting)
    const mainStream = this.videoStreams[0];
    const mainAspect = mainStream.width / mainStream.height;

    let panelWidth, panelHeight;
    let layouts = [];

    if (numStreams === 1) {
      // Single camera: fill the panel
      if (mainAspect > maxWidth / maxHeight) {
        panelWidth = maxWidth;
        panelHeight = maxWidth / mainAspect;
      } else {
        panelHeight = maxHeight;
        panelWidth = maxHeight * mainAspect;
      }

      layouts.push({
        stream: mainStream,
        x: 0,
        y: 0,
        width: panelWidth - padding * 2,
        height: panelHeight - padding * 2
      });

    } else if (numStreams === 2) {
      // Two cameras: main on top, other below, equal size
      const streamHeight = (maxHeight - padding * 3) / 2;
      
      // Calculate width based on main camera aspect ratio
      panelWidth = Math.min(maxWidth, streamHeight * mainAspect + padding * 2);
      panelHeight = maxHeight;
      
      const streamWidth = panelWidth - padding * 2;
      const actualStreamHeight = streamWidth / mainAspect;
      
      // Recalculate panel height to fit both streams
      panelHeight = actualStreamHeight * 2 + padding * 3;
      
      // Clamp to maxHeight
      if (panelHeight > maxHeight) {
        panelHeight = maxHeight;
        const availableHeight = (panelHeight - padding * 3) / 2;
        panelWidth = Math.min(maxWidth, availableHeight * mainAspect + padding * 2);
      }
      
      const finalStreamWidth = panelWidth - padding * 2;
      const finalStreamHeight = (panelHeight - padding * 3) / 2;

      // Main on top
      layouts.push({
        stream: mainStream,
        x: 0,
        y: finalStreamHeight / 2 + padding / 2,
        width: finalStreamWidth,
        height: finalStreamHeight
      });

      // Other below
      layouts.push({
        stream: this.videoStreams[1],
        x: 0,
        y: -(finalStreamHeight / 2 + padding / 2),
        width: finalStreamWidth,
        height: finalStreamHeight
      });

    } else {
      // 3+ cameras: main on top (full width), others split the bottom row
      const otherStreams = this.videoStreams.slice(1);
      const numBottom = otherStreams.length;

      // Top stream takes roughly 60% of height, bottom row takes 40%
      const topHeightRatio = 0.6;
      const bottomHeightRatio = 0.4;

      // Calculate based on main camera aspect
      panelWidth = Math.min(maxWidth, (maxHeight * topHeightRatio) * mainAspect);
      panelHeight = maxHeight;

      const topHeight = (panelHeight - padding * 3) * topHeightRatio;
      const bottomHeight = (panelHeight - padding * 3) * bottomHeightRatio;
      const topWidth = panelWidth - padding * 2;

      // Main on top
      layouts.push({
        stream: mainStream,
        x: 0,
        y: bottomHeight / 2 + padding / 2,
        width: topWidth,
        height: topHeight
      });

      // Others on bottom, split evenly
      const bottomStreamWidth = (panelWidth - padding * (numBottom + 1)) / numBottom;
      const totalBottomWidth = bottomStreamWidth * numBottom + padding * (numBottom - 1);
      const startX = -totalBottomWidth / 2 + bottomStreamWidth / 2;

      otherStreams.forEach((stream, idx) => {
        layouts.push({
          stream: stream,
          x: startX + idx * (bottomStreamWidth + padding),
          y: -(topHeight / 2 + padding / 2),
          width: bottomStreamWidth,
          height: bottomHeight
        });
      });
    }

    // Update panel size (panel is the box itself)
    this.panel.setAttribute('width', panelWidth);
    this.panel.setAttribute('height', panelHeight);

    // Create video planes for each layout
    layouts.forEach(layout => this.createVideoPlane(layout));

    console.log(`Panel laid out with ${numStreams} streams: ${panelWidth.toFixed(2)}x${panelHeight.toFixed(2)}`);
  },

  createVideoPlane: function(layout) {
    const { stream, x, y, width, height } = layout;

    // Remove placeholder text
    if (stream.textEl && stream.textEl.parentNode) {
      stream.textEl.parentNode.removeChild(stream.textEl);
    }

    // Use the original WebRTC video element directly as the A-Frame texture.
    // Avoid creating a second video element with the same srcObject, which can add
    // browser-side buffering/copying.
    const assets = document.querySelector('a-assets') || this.createAssets();

    stream.videoEl.id = `asset-video-stream-${stream.index}`;
    stream.videoEl.setAttribute('playsinline', '');
    stream.videoEl.setAttribute('autoplay', '');
    stream.videoEl.muted = true;

    if (!stream.videoEl.parentNode) {
      assets.appendChild(stream.videoEl);
    }

    stream.videoEl.play().catch(e => console.log('Video play error:', e));

    // Create video plane
    const planeEl = document.createElement('a-plane');
    planeEl.setAttribute('position', `${x} ${y} 0.026`);
    planeEl.setAttribute('width', width);
    planeEl.setAttribute('height', height);
    planeEl.setAttribute('material', `shader: flat; src: #asset-video-stream-${stream.index}; side: front`);
    this.panel.appendChild(planeEl);
    stream.planeEl = planeEl;

    // Add label at the top of this stream with semi-transparent background
    const labelHeight = 0.08;
    const labelY = y + height / 2 - labelHeight / 2;
    
    // Estimate text width based on character count (approx 0.05 per character at width 1.2)
    const textPadding = 0.04;
    const charWidth = 0.045;
    const labelTextWidth = stream.cameraName.length * charWidth + textPadding * 2;
    
    // Semi-transparent background for label (sized to text)
    const labelBgEl = document.createElement('a-plane');
    labelBgEl.setAttribute('position', `${x} ${labelY} 0.027`);
    labelBgEl.setAttribute('width', labelTextWidth);
    labelBgEl.setAttribute('height', labelHeight);
    labelBgEl.setAttribute('material', 'shader: flat; color: #000000; opacity: 0.5; transparent: true');
    this.panel.appendChild(labelBgEl);
    
    // Label text
    const labelEl = document.createElement('a-text');
    labelEl.setAttribute('value', stream.cameraName);
    labelEl.setAttribute('align', 'center');
    labelEl.setAttribute('position', `${x} ${labelY} 0.028`);
    labelEl.setAttribute('width', '1.2');
    labelEl.setAttribute('color', '#ffffff');
    this.panel.appendChild(labelEl);

    console.log(`Created video plane for ${stream.cameraName} at (${x.toFixed(2)}, ${y.toFixed(2)}) size ${width.toFixed(2)}x${height.toFixed(2)}`);
  },

  createAssets: function() {
    const assets = document.createElement('a-assets');
    this.el.sceneEl.insertBefore(assets, this.el.sceneEl.firstChild);
    return assets;
  },

  /**
   * Remove all panels
   */
  clearPanels: function() {
    WebRTCManager.disconnectAll();
    // Clean up video elements
    this.videoStreams.forEach(stream => {
      if (stream.videoEl && stream.videoEl.parentNode) {
        stream.videoEl.parentNode.removeChild(stream.videoEl);
      }
    });
    this.videoStreams = [];
    this.streamsReady = 0;

    while (this.el.firstChild) {
      this.el.removeChild(this.el.firstChild);
    }
    this.panel = null;
  },

  /**
   * Refresh panels (re-fetch cameras and recreate)
   */
  refresh: async function(force = false) {
    if (this.refreshing) return;
    const now = performance.now();
    if (!force && now - this.lastRefreshAt < 8000) return;
    this.refreshing = true;
    this.lastRefreshAt = now;
    try {
      const cameras = await WebRTCManager.getCameras();
      const expected = this.sortCameras(cameras.slice()).join('|');
      const current = this.videoStreams.map(stream => stream.cameraName).join('|');
      if (cameras.length && expected === current && this.videoStreams.length) {
        // Preserve the existing video elements and A-Frame textures. Replacing
        // them during an active WebRTC handoff can permanently cache a black
        // texture on Chromium-based headsets.
        WebRTCManager.disconnectAll();
        await new Promise(resolve => setTimeout(resolve, 250));
        await Promise.all(this.videoStreams.map(async stream => {
          stream.lastVideoTime = -1;
          stream.stalledChecks = 0;
          const connected = await WebRTCManager.connectToCamera(stream.cameraName, stream.videoEl);
          if (connected) await this.waitForVideoFrame(stream.videoEl);
        }));
      } else {
        this.clearPanels();
        await this.createUnifiedPanel();
      }
    } finally {
      this.refreshing = false;
    }
  },

  checkCameraHealth: async function() {
    if (this.refreshing) return;
    const cameras = await WebRTCManager.getCameras();
    // During a server restart the endpoint is temporarily unavailable. Keep
    // the existing panels in place instead of making them disappear.
    if (!cameras.length) return;
    const expected = this.sortCameras(cameras.slice()).join('|');
    const current = this.videoStreams.map(stream => stream.cameraName).join('|');
    const stale = Object.values(WebRTCManager.connections).some(pc =>
      ['failed', 'closed'].includes(pc.iceConnectionState)
    );
    const stalled = this.videoStreams.some(stream => {
      const videoTime = Number(stream.videoEl?.currentTime || 0);
      if (videoTime > stream.lastVideoTime + 0.01) {
        stream.lastVideoTime = videoTime;
        stream.stalledChecks = 0;
        return false;
      }
      stream.stalledChecks += 1;
      return stream.ready && stream.stalledChecks >= 5;
    });
    if (expected !== current || stale || stalled) await this.refresh();
  },

  remove: function() {
    if (this.healthTimer) window.clearInterval(this.healthTimer);
    try {
      if (this.panel) {
        this.panel.removeEventListener('grab-start', this.onPanelGrabStart);
        this.panel.removeEventListener('grab-end', this.onPanelGrabEnd);
      }
    } catch (_) { /* listener removal is best-effort */ }
    this.clearPanels();
  }
});
