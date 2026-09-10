/*
 * Best-effort Quest Gamepad haptics.
 *
 * WebXR exposes controller input, while haptics support is provided by the
 * controller Gamepad when the browser/headset makes it available. Feedback
 * is optional and is never part of the teleoperation control path.
 */
(function() {
  const controllers = new Map();
  const lastPatternAt = new Map();
  const MIN_INTERVAL_MS = 250;
  const PATTERN_GAP_MS = 42;

  function registerController(hand, component) {
    if (hand && component) controllers.set(hand, component);
  }

  function unregisterController(hand, component) {
    if (controllers.get(hand) === component) controllers.delete(hand);
  }

  function pulseComponent(component, intensity, durationMs, key, rateLimit) {
    try {
      if (!component || typeof component.getControllerGamepad !== 'function') return;
      const gamepad = component.getControllerGamepad();
      const actuator = gamepad && gamepad.hapticActuators && gamepad.hapticActuators[0];
      if (!actuator || typeof actuator.pulse !== 'function') return;

      if (rateLimit) {
        const now = performance.now();
        const pulseKey = key + ':' + (component.hand || 'controller');
        if (now - (lastPatternAt.get(pulseKey) ?? -Infinity) < MIN_INTERVAL_MS) return;
        lastPatternAt.set(pulseKey, now);
      }

      const result = actuator.pulse(
        Math.max(0, Math.min(1, Number(intensity) || 0)),
        Math.max(10, Math.min(90, Number(durationMs) || 20))
      );
      if (result && typeof result.catch === 'function') result.catch(function() {});
      return true;
    } catch (_) {
      // Unsupported or broken haptics are a no-op by design.
      return false;
    }
  }

  function selectedControllers(hand) {
    if (hand === 'left' || hand === 'right') {
      return [[hand, controllers.get(hand)]];
    }
    return Array.from(controllers.entries());
  }

  function pulsePattern(hand, intensity, pulses) {
    // Gate the complete cue once per controller. Delayed components share
    // this decision, so they cannot bypass the cooldown or outlive a
    // suppressed primary pulse.
    const accepted = [];
    const now = performance.now();
    selectedControllers(hand).forEach(function(entry) {
      const controllerHand = entry[0];
      const component = entry[1];
      const patternKey = 'pattern:' + controllerHand;
      if (now - (lastPatternAt.get(patternKey) ?? -Infinity) < MIN_INTERVAL_MS) return;
      if (pulseComponent(component, intensity, pulses[0][0], pulses[0][1], false)) {
        lastPatternAt.set(patternKey, now);
        accepted.push({ hand: controllerHand, component });
      }
    });
    if (!accepted.length) return;
    pulses.slice(1).forEach(function(spec, index) {
      setTimeout(function() {
        accepted.forEach(function(entry) {
          // A controller can be replaced while a cue is in flight. Never
          // send delayed components to a stale WebXR component.
          if (controllers.get(entry.hand) !== entry.component) return;
          pulseComponent(entry.component, intensity, spec[0], spec[1], false);
        });
      }, PATTERN_GAP_MS * (index + 1));
    });
  }

  function handleEvent(message) {
    if (!message || typeof message.event !== 'string') return;
    const intensity = Math.max(0.12, Math.min(0.45, Number(message.intensity) || 0.22));
    const hand = message.hand || 'all';
    const pattern = message.pattern || (
      message.event === 'ee_clamp' && message.kind === 'step' ? 'ee' : 'joint'
    );
    if (pattern === 'combined') {
      // Combined actual events are a distinct three-pulse cue: joint clamp
      // (one) plus EE step clamp (two).
      pulsePattern(hand, intensity, [[26, 'clamp'], [22, 'clamp-combined-ee-1'], [22, 'clamp-combined-ee-2']]);
    } else if (pattern === 'ee' && message.event === 'ee_clamp' && message.kind === 'step') {
      pulsePattern(hand, intensity, [[28, 'clamp'], [22, 'clamp-ee-second']]);
    } else if (message.event === 'joint_clamp') {
      pulsePattern(hand, intensity, [[30, 'clamp']]);
    }
  }

  window.telerobotHaptics = {
    registerController: registerController,
    unregisterController: unregisterController,
    handleEvent: handleEvent
  };
})();
