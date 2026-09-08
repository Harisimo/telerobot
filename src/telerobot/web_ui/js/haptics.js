/*
 * Best-effort Quest Gamepad haptics.
 *
 * WebXR exposes controller input, while haptics support is provided by the
 * controller Gamepad when the browser/headset makes it available. Feedback
 * is optional and is never part of the teleoperation control path.
 */
(function() {
  const controllers = new Map();
  const lastPulseAt = new Map();
  const MIN_INTERVAL_MS = 250;

  function registerController(hand, component) {
    if (hand && component) controllers.set(hand, component);
  }

  function unregisterController(hand, component) {
    if (controllers.get(hand) === component) controllers.delete(hand);
  }

  function pulseComponent(component, intensity, durationMs, key) {
    try {
      if (!component || typeof component.getControllerGamepad !== 'function') return;
      const gamepad = component.getControllerGamepad();
      const actuator = gamepad && gamepad.hapticActuators && gamepad.hapticActuators[0];
      if (!actuator || typeof actuator.pulse !== 'function') return;

      const now = performance.now();
      const pulseKey = key + ':' + (component.hand || 'controller');
      if (now - (lastPulseAt.get(pulseKey) ?? -Infinity) < MIN_INTERVAL_MS) return;
      lastPulseAt.set(pulseKey, now);

      const result = actuator.pulse(
        Math.max(0, Math.min(1, Number(intensity) || 0)),
        Math.max(10, Math.min(90, Number(durationMs) || 20))
      );
      if (result && typeof result.catch === 'function') result.catch(function() {});
    } catch (_) {
      // Unsupported or broken haptics are a no-op by design.
    }
  }

  function pulse(hand, intensity, durationMs, key) {
    if (hand === 'left' || hand === 'right') {
      pulseComponent(controllers.get(hand), intensity, durationMs, key);
      return;
    }
    controllers.forEach(function(component) {
      pulseComponent(component, intensity, durationMs, key);
    });
  }

  function handleEvent(message) {
    if (!message || typeof message.event !== 'string') return;
    const intensity = Math.max(0.12, Math.min(0.45, Number(message.intensity) || 0.22));
    if (message.event === 'ee_clamp' && message.kind === 'step') {
      pulse(message.hand || 'all', intensity, 28, 'clamp');
    } else if (message.event === 'joint_clamp') {
      pulse(message.hand || 'all', intensity, 30, 'clamp');
    }
  }

  window.telerobotHaptics = {
    registerController: registerController,
    unregisterController: unregisterController,
    handleEvent: handleEvent
  };
})();
