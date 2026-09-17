/**
 * VR Button Component
 * A reusable button that shades on trigger press and fires action on trigger release
 */

// Release threshold for the trigger-held UI interaction: an analog trigger
// rarely rests at exactly 0 (e.g. 0.02), so the release path fires at or
// below this value. The press threshold stays above 0.5. A release that never
// reaches this threshold keeps the manager's interaction set occupied (which
// suppresses a trigger-engage mapping), so the threshold must stay well
// below the press threshold and well above typical analog rest noise.
var UI_TRIGGER_RELEASE_THRESHOLD = 0.1;

AFRAME.registerComponent('vr-button', {
  schema: {
    width: { type: 'number', default: 0.15 },
    height: { type: 'number', default: 0.06 },
    color: { type: 'color', default: '#4CAF50' },
    hoverColor: { type: 'color', default: '#66BB6A' },
    pressedColor: { type: 'color', default: '#2E7D32' },
    text: { type: 'string', default: 'Button' },
    textColor: { type: 'color', default: '#ffffff' },
    textWidth: { type: 'number', default: 0.3 },
    // Optional a-text wrap-count applied SYNCHRONOUSLY at creation.
    // 0 (default) leaves the A-Frame default untouched. A post-insertion
    // setAttribute would race A-Frame's async component init (the text
    // entity does not exist yet when the caller appends the button), so the
    // wrap must travel with the creation data instead of a later lookup.
    textWrapCount: { type: 'number', default: 0 },
    disabled: { type: 'boolean', default: false }
  },

  init: function() {
    this.isHovered = false;
    this.isPressed = false;
    this.uiInteractionActive = false;
    this.baseColor = this.data.color;

    // Safety: after a button fires once, require the controller ray
    // to leave and re-enter before the button can fire again.
    // This prevents the Reset button from repeatedly firing when the
    // user keeps pointing at it and presses the trigger for gripper control.
    this.mustRehoverBeforeNextPress = false;
    
    // Bind methods
    this.onTriggerChanged = this.onTriggerChanged.bind(this);
    this.onMouseEnter = this.onMouseEnter.bind(this);
    this.onMouseLeave = this.onMouseLeave.bind(this);
    
    this.createButton();
    this.addEventListeners();
  },

  createButton: function() {
    const { width, height, color, text, textColor, textWidth, textWrapCount } = this.data;
    
    // Button background
    this.el.setAttribute('geometry', {
      primitive: 'plane',
      width: width,
      height: height
    });
    this.el.setAttribute('material', {
      color: color,
      opacity: 0.9,
      shader: 'flat'
    });
    this.el.classList.add('clickable');
    
    // Button text
    this.buttonText = document.createElement('a-text');
    this.buttonText.setAttribute('value', text);
    this.buttonText.setAttribute('align', 'center');
    this.buttonText.setAttribute('position', '0 0 0.005');
    this.buttonText.setAttribute('width', textWidth);
    this.buttonText.setAttribute('color', textColor);
    if (textWrapCount > 0) {
      // Set at creation so the text entity exists: A-Frame 1.5.0 sizes an
      // a-text glyph cell as width/(wrapCount+0.5). Set post-insertion this
      // re-layouts, but only if the entity already exists.
      this.buttonText.setAttribute('wrap-count', String(textWrapCount));
    }
    this.el.appendChild(this.buttonText);
  },

  addEventListeners: function() {
    // Raycaster hover events
    this.el.addEventListener('raycaster-intersected', this.onMouseEnter);
    this.el.addEventListener('raycaster-intersected-cleared', this.onMouseLeave);
    
  },

  _findControllerEntity: function(raycasterEl) {
    var current = raycasterEl;
    while (current) {
      if (current.hasAttribute && current.hasAttribute('meta-touch-controls')) {
        return current;
      }
      current = current.parentElement;
    }
    return raycasterEl;  // fallback
  },

  _disarmAfterAction: function() {
    // Fully disarm the button after it fires a button-action.
    // A-Frame can fire spurious raycaster-intersected/cleared events
    // when the button material changes (e.g. setDisabled/setColor).
    // The timestamp guard below ignores those events for 1000 ms
    // so the button cannot accidentally re-arm during visual updates.
    if (this.hoveringController) {
      this.hoveringController.removeEventListener('triggerchanged', this.onTriggerChanged);
      this.hoveringController = null;
    }
    this.isHovered = false;
    this.isPressed = false;
    this._endUiInteraction();
    this.mustRehoverBeforeNextPress = true;
    this._disarmedAt = performance.now();
    this.el.setAttribute('material', 'color', this.baseColor);
    this.el.setAttribute('scale', '1 1 1');
  },

  _beginUiInteraction: function() {
    if (this.uiInteractionActive) return;
    this.uiInteractionActive = true;
    if (window.webSocketManager && typeof window.webSocketManager.beginUiButtonInteraction === 'function') {
      window.webSocketManager.beginUiButtonInteraction(this.el);
    }
  },

  _endUiInteraction: function() {
    if (!this.uiInteractionActive) return;
    this.uiInteractionActive = false;
    if (window.webSocketManager && typeof window.webSocketManager.endUiButtonInteraction === 'function') {
      window.webSocketManager.endUiButtonInteraction(this.el);
    }
  },

  onMouseEnter: function(event) {
    if (this.data.disabled) return;

    // If the button was recently disarmed, ignore spurious raycaster
    // re-entries triggered by material updates.  The user must wait
    // for the cooldown and genuinely move the ray away and back.
    if (this._disarmedAt && (performance.now() - this._disarmedAt) < 300) {
      return;
    }
    this._disarmedAt = undefined;

    this.mustRehoverBeforeNextPress = false;
    this.isHovered = true;

    // Assume the trigger is already held when the ray enters the button.
    // The flag is cleared when the first triggerchanged event with a
    // value below 0.1 arrives. This prevents accidental button clicks
    // when the user sweeps the laser over a button while already
    // holding the trigger for gripper control.
    this._triggerWasPressedOnEntry = true;

    // Walk from the raycaster entity up to the hand controller entity
    // that actually receives triggerchanged events.
    var raycasterEl = (event.detail && event.detail.el) || null;
    this.hoveringController = raycasterEl ? this._findControllerEntity(raycasterEl) : null;

    if (this.hoveringController) {
      this.hoveringController.addEventListener('triggerchanged', this.onTriggerChanged);
    }

    if (!this.isPressed) {
      this.el.setAttribute('material', 'color', this.data.hoverColor);
      this.el.setAttribute('scale', '1.05 1.05 1.05');
    }
  },

  onMouseLeave: function(event) {
    this.el.setAttribute('scale', '1 1 1');

    // Always remove the triggerchanged listener, regardless of disabled state.
    if (this.hoveringController) {
      this.hoveringController.removeEventListener('triggerchanged', this.onTriggerChanged);
      this.hoveringController = null;
    }

    this.isHovered = false;

    // Reset pressed state if we leave while pressed (cancel the action).
    if (this.isPressed) {
      this.isPressed = false;
    }
    this._endUiInteraction();

    // Do NOT clear mustRehoverBeforeNextPress here — leave and re-enter
    // is handled by onMouseEnter, and this avoids spurious clears from
    // material-update-triggered raycaster events.
    if (this.data.disabled) return;

    this.el.setAttribute('material', 'color', this.baseColor);
  },

  onTriggerChanged: function(event) {
    if (this.data.disabled || !this.isHovered) return;

    if (this.mustRehoverBeforeNextPress) return;

    var triggerValue = (event.detail && typeof event.detail.value === 'number') ? event.detail.value : 0;

    // Clear the "held on entry" guard as soon as the trigger is released
    // (or was already released).  Without this, hovering with the trigger
    // idle causes the first press to be blocked because no low-value event
    // arrives before the press.
    if (triggerValue < 0.2) {
      this._triggerWasPressedOnEntry = false;
    }

    // Trigger pressed past 50% - button is pressed.
    // Block the press if the trigger was already held when the ray entered.
    if (triggerValue > 0.5 && !this.isPressed && !this._triggerWasPressedOnEntry) {
      this.isPressed = true;

      // This button owns the trigger press. Neutralize only the gripper
      // field until the action is released or cancelled.
      this._beginUiInteraction();

      // Let safety-sensitive buttons suppress the input that activated them
      // before the next controller frame is sent.
      this.el.emit('button-press', { button: this.el }, false);

      // Visual feedback - darken the button.
      this.el.setAttribute('material', 'color', this.data.pressedColor);
      this.el.setAttribute('scale', '0.95 0.95 0.95');
    }
    // Trigger released (at/below the release threshold, not exactly zero:
    // analog rest values like 0.02-0.04 must still end the interaction)
    // while button was pressed - fire action.
    else if (triggerValue <= UI_TRIGGER_RELEASE_THRESHOLD && this.isPressed) {
      // Fire the action event.
      this.el.emit('button-action', { button: this.el }, false);

      // Fully disarm: remove listener, reset hover/pressed state,
      // return to normal visual, require ray to leave and re-enter.
      this._disarmAfterAction();
    }
  },

  update: function(oldData) {
    this.baseColor = this.data.color;

    if (this.buttonText) {
      this.buttonText.setAttribute('value', this.data.text);
      this.buttonText.setAttribute('color', this.data.textColor);
    }

    if (this.data.disabled) {
      this._endUiInteraction();
      this.el.setAttribute('material', 'color', '#888888');
      this.el.setAttribute('scale', '1 1 1');
    } else if (!this.isHovered && !this.isPressed) {
      this.el.setAttribute('material', 'color', this.baseColor);
    }
  },

  // Public methods to update button state
  setText: function(text) {
    this.el.setAttribute('vr-button', 'text', text);
  },

  setColor: function(color) {
    this.el.setAttribute('vr-button', 'color', color);
  },

  setDisabled: function(disabled) {
    this.el.setAttribute('vr-button', 'disabled', disabled);
  },

  remove: function() {
    this.el.removeEventListener('raycaster-intersected', this.onMouseEnter);
    this.el.removeEventListener('raycaster-intersected-cleared', this.onMouseLeave);

    if (this.hoveringController) {
      this.hoveringController.removeEventListener('triggerchanged', this.onTriggerChanged);
    }
    this._endUiInteraction();

    if (this.buttonText && this.buttonText.parentNode) {
      this.buttonText.parentNode.removeChild(this.buttonText);
    }
  }
});
