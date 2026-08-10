/*
 * Tiny, asset-free recording cues for WebXR. The first countdown sound is
 * played from the user's button press, which unlocks Web Audio on Quest and
 * other browsers that disallow automatic playback.
 */
(function() {
  let context = null;

  function audioContext() {
    if (context) return context;
    const AudioContext = window.AudioContext || window.webkitAudioContext;
    if (!AudioContext) return null;
    context = new AudioContext();
    return context;
  }

  function tone(frequency, startDelay, duration, volume) {
    try {
      const audio = audioContext();
      if (!audio) return;
      // Calling resume while handling the button action preserves mobile/Quest
      // autoplay rules. Scheduled tones remain silent if the browser refuses.
      if (audio.state === 'suspended') audio.resume().catch(() => {});
      const start = audio.currentTime + startDelay;
      const oscillator = audio.createOscillator();
      const gain = audio.createGain();
      oscillator.type = 'sine';
      oscillator.frequency.setValueAtTime(frequency, start);
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(volume, start + 0.008);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + duration);
      oscillator.connect(gain);
      gain.connect(audio.destination);
      oscillator.start(start);
      oscillator.stop(start + duration + 0.01);
    } catch (_) {
      // Audio is a convenience; it must never affect recording controls.
    }
  }

  window.telerobotRecordingCues = {
    countdown(value) {
      // The displayed sequence is 3, 2, 1, so invert the number when
      // choosing pitch: each chirp rises as recording gets closer.
      tone(520 + (4 - (Number(value) || 1)) * 140, 0, 0.075, 0.045);
    },
    recordingStarted() {
      tone(880, 0, 0.09, 0.055);
      tone(1175, 0.12, 0.12, 0.055);
    },
    recordingStopped() {
      tone(660, 0, 0.09, 0.05);
      tone(440, 0.12, 0.14, 0.05);
    }
  };
})();
