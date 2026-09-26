/**
 * D3 raw tick probe (diagnostic-only).
 *
 * A tiny UNTHROTTLED A-Frame component that records the raw A-Frame/XR tick
 * cadence while a D1 capture is recording. It never replaces or wraps the
 * render loop: `tick` only appends `performance.now()` to a bounded ring and
 * increments a frame id. All work is fail-safe; failures are swallowed so the
 * teleoperation path is never affected.
 *
 * Attach is programmatic (see `enable`): index.html only gains a script tag.
 * Exposes `window.__telerobotD3` with enable/disable/snapshot/currentFrameId.
 */
(function () {
  'use strict';

  var MAX_RAW_TIMES = 8192;
  var MAX_FRAME_RATE_SAMPLES = 512;
  var FRAME_RATE_EVERY_N_TICKS = 60;

  var state = {
    enabled: false,
    frameId: 0,
    times: [],
    frameRates: [],
    tickCount: 0,
    attached: false
  };

  function nowMs(fallback) {
    try {
      if (typeof performance !== 'undefined' && performance && typeof performance.now === 'function') {
        return performance.now();
      }
    } catch (_) { /* fall through to the A-Frame timestamp */ }
    return typeof fallback === 'number' ? fallback : 0;
  }

  function sampleFrameRate(tMs) {
    // Sparse XR session frameRate sample; null when unavailable (2D page,
    // no immersive session, or older runtime without the attribute).
    var rate = null;
    try {
      var probe = null;
      if (typeof document !== 'undefined' && document && typeof document.querySelector === 'function') {
        probe = document.querySelector('[d3-tick-probe]');
      }
      var sceneEl = probe && probe.sceneEl ? probe.sceneEl : null;
      var session = null;
      if (sceneEl && sceneEl.renderer && sceneEl.renderer.xr &&
          typeof sceneEl.renderer.xr.getSession === 'function') {
        session = sceneEl.renderer.xr.getSession();
      }
      if (session && typeof session.frameRate === 'number' && isFinite(session.frameRate)) {
        rate = session.frameRate;
      }
    } catch (_) { rate = null; }
    try {
      state.frameRates.push({ t_ms: tMs, frame_rate: rate });
      if (state.frameRates.length > MAX_FRAME_RATE_SAMPLES) {
        state.frameRates.splice(0, state.frameRates.length - MAX_FRAME_RATE_SAMPLES);
      }
    } catch (_) { /* bounded-ring bookkeeping must never throw */ }
  }

  function recordTick(time) {
    if (!state.enabled) return;
    try {
      var tMs = nowMs(time);
      state.times.push(tMs);
      state.frameId += 1;
      if (state.times.length > MAX_RAW_TIMES) {
        state.times.splice(0, state.times.length - MAX_RAW_TIMES);
      }
      state.tickCount += 1;
      if (state.tickCount % FRAME_RATE_EVERY_N_TICKS === 0) {
        sampleFrameRate(tMs);
      }
    } catch (_) { /* diagnostic-only: never break the render loop */ }
  }

  function attach() {
    if (state.attached) return true;
    try {
      if (typeof AFRAME === 'undefined' || !AFRAME || typeof AFRAME.registerComponent !== 'function') {
        return false;
      }
      if (!AFRAME.components || !AFRAME.components['d3-tick-probe']) {
        AFRAME.registerComponent('d3-tick-probe', {
          tick: function (time) { recordTick(time); }
        });
      }
      if (typeof document !== 'undefined' && document && typeof document.querySelector === 'function') {
        var scene = document.querySelector('a-scene');
        if (scene && typeof scene.setAttribute === 'function' && !scene.hasAttribute('d3-tick-probe')) {
          scene.setAttribute('d3-tick-probe', '');
        }
      }
      state.attached = true;
      return true;
    } catch (_) { return false; }
  }

  try {
    if (typeof window !== 'undefined' && window) {
      window.__telerobotD3 = {
        enable: function () {
          try {
            attach();
            state.enabled = true;
            return true;
          } catch (_) { return false; }
        },
        disable: function () {
          try { state.enabled = false; } catch (_) { /* keep fail-safe */ }
          return state.times.length;
        },
        reset: function () {
          try {
            state.frameId = 0;
            state.times.length = 0;
            state.frameRates.length = 0;
            state.tickCount = 0;
          } catch (_) { /* keep fail-safe */ }
          return 0;
        },
        currentFrameId: function () {
          try { return state.frameId; } catch (_) { return 0; }
        },
        isEnabled: function () {
          try { return state.enabled === true; } catch (_) { return false; }
        },
        snapshot: function () {
          try {
            return {
              frameId: state.frameId,
              rawTimes: state.times.slice(),
              frameRates: state.frameRates.map(function (entry) {
                return { t_ms: entry.t_ms, frame_rate: entry.frame_rate };
              })
            };
          } catch (_) {
            return { frameId: 0, rawTimes: [], frameRates: [] };
          }
        }
      };
    }
  } catch (_) { /* exposing the API must never break page load */ }
})();
