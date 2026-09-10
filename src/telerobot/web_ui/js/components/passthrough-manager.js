/**
 * Passthrough Manager Component
 * Keeps the accepted immersive-AR scene in passthrough mode.
 *
 * `enter-vr` is emitted around the browser's session transition.  At that
 * point WebXR's renderer session is not guaranteed to be observable yet, so
 * an absent session is not evidence that AR is unsupported.  B3 deliberately
 * treated entry as successful and only changed scene visibility; retain that
 * behavior here.  Unsupported requests are reported by wrapping A-Frame's
 * actual user-gesture `enterAR()` call so only a real throw/rejection is
 * treated as an AR failure.
 */
AFRAME.registerComponent('passthrough-manager', {
  init: function () {
    this.sky = document.querySelector('a-sky');
    this.floor = document.querySelector('a-plane');
    this.passthroughEnabled = true;
    this.arSupported = true;
    this.immersiveSessionActive = false;
    
    // Listen for the session start
    this.el.sceneEl.addEventListener('enter-vr', () => {
      // Match B3: do not probe renderer.xr.getSession() during the entry
      // transition.  A-Frame/browser timing can expose it a frame later.
      this.arSupported = true;
      this.immersiveSessionActive = true;
      this.setPassthrough(true);
    });

    // A-Frame 1.5's xr-mode-ui calls scene.enterAR() directly.  Wrap that
    // method without changing the call site, preserving the browser's
    // user-gesture boundary while observing genuine throw/rejection failures.
    const scene = this.el.sceneEl;
    const enterAR = scene.enterAR;
    if (typeof enterAR === 'function' && !scene.__telerobotEnterARWrapped) {
      const reportFailure = (error) => {
        this.arSupported = false;
        window.dispatchEvent(new CustomEvent('telerobot-ar-unsupported', {
          detail: { error: error?.message || String(error || 'AR unavailable') }
        }));
      };
      scene.enterAR = function (...args) {
        let result;
        try {
          result = enterAR.apply(this, args);
        } catch (error) {
          reportFailure(error);
          throw error;
        }
        if (result && typeof result.catch === 'function') {
          return result.catch((error) => {
            reportFailure(error);
            throw error;
          });
        }
        return result;
      };
      scene.__telerobotEnterARWrapped = true;
    }

    this.el.sceneEl.addEventListener('exit-vr', () => {
      // Only an entered immersive session can be lost.  Do not signal a
      // session loss for the ordinary non-immersive page before entry.
      if (this.immersiveSessionActive) {
        this.immersiveSessionActive = false;
        window.dispatchEvent(new CustomEvent('telerobot-ar-session-lost'));
      }
      this.setPassthrough(false);
    });
  },
  setPassthrough: function (enabled) {
    this.passthroughEnabled = enabled;
    this.updateVisibility();
  },
  updateVisibility: function () {
    // Hide environment when passthrough is enabled
    this.sky.setAttribute('visible', !this.passthroughEnabled);
    if (this.floor) this.floor.setAttribute('visible', !this.passthroughEnabled);
  }
});
