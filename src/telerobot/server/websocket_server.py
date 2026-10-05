import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
import ssl
import threading
import time
from collections import deque
from collections.abc import Mapping
from pathlib import Path

try:
    import websockets as _websockets
except ModuleNotFoundError:  # pragma: no cover - exercised by minimal hosts
    _websockets = None
from telerobot.control_bindings import (
    CONTROL_INPUT_IDS,
    CONTROL_SCHEME_OPTIONS,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from telerobot.config import (
    normalize_gripper_speed_mode,
    normalize_wrist_roll_speed_mode,
)
from telerobot.logger import get_logger
from telerobot.outage_telemetry import DiagnosticRing


JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)
RESET_REQUEST_KEYS = {
    "type",
    "request_id",
    "issued_at",
    "prepared_state",
    "target_state",
    "signature",
}
DATASET_POSE_PREVIEW_KEYS = {"type", "target_state", "dataset_digest"}
DATASET_POSE_REQUEST_KEYS = RESET_REQUEST_KEYS | {"dataset_digest"}
POLICY_START_KEYS = {"type", "session_id", "issued_at", "signature"}
POLICY_ACTION_KEYS = {"type", "session_id", "sequence", "action", "signature"}
POLICY_STOP_KEYS = {"type", "session_id", "sequence", "signature"}
GRIPPER_REQUEST_TTL_SECONDS = 30.0
GRIPPER_REQUEST_FUTURE_TOLERANCE_SECONDS = 5.0
# The WebXR sender publishes frames at roughly 60 Hz; the backend consumes the
# newest frame in the configured 30 Hz robot-command loop. 300 ms tolerates
# several delayed frames while bounding retained velocity-like input.
CONTROLLER_INPUT_TIMEOUT_SECONDS = 0.3
def normalize_natural_wrist_arc(value):
    """Normalize a Natural Wrist Arc mode to the canonical Off/On token."""
    if isinstance(value, bool):
        return "On" if value else "Off"
    if not isinstance(value, str):
        return "Off"
    return "On" if value.strip().lower() == "on" else "Off"


# Policy clients must keep producing signed actions; an open but silent
# inference socket must not retain motor ownership indefinitely.  This is
# longer than the rollout's bounded warm-up so a slow first inference can
# complete without losing ownership before the first action is delivered.
POLICY_SESSION_TIMEOUT_SECONDS = 35.0
CONTROLLER_INPUT_NEUTRAL_DEADZONE = 0.15
# Quest/WebXR gamepad trigger values are normalized to [0, 1].  The frontend
# uses half-press (0.5) as the gripper hold-neutral value (zero velocity);
# the released finger-off raw value 0.0 is a full-scale direction command,
# not neutral.
CONTROLLER_TRIGGER_NEUTRAL = 0.5
CONTROLLER_TRIGGER_NEUTRAL_TOLERANCE = 0.05
MAX_PREPARED_STATE_CHANGE = 1.0
REQUEST_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
WEBSOCKET_STARTUP_TIMEOUT_SECONDS = 10.0
_CLAMP_MODES = ("Off", "Low", "Medium", "High", "Custom")
_CUSTOM_DEG_MIN, _CUSTOM_DEG_MAX = 0.1, 100.0
_CUSTOM_CM_MIN, _CUSTOM_CM_MAX = 0.1, 100.0






def create_reset_signature(
    secret, request_id, issued_at, prepared_state, target_state
):
    """Bind one reset confirmation to the displayed current and startup poses."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    payload = json.dumps(
        {
            "issued_at": issued_at,
            "prepared_state": prepared_state,
            "request_id": request_id,
            "target_state": target_state,
        },
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()


def create_dataset_pose_signature(
    secret, request_id, issued_at, prepared_state, target_state, dataset_digest
):
    """Bind one dataset-pose transition to its exact dataset-derived target."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    payload = json.dumps(
        {
            "dataset_digest": dataset_digest,
            "issued_at": issued_at,
            "prepared_state": prepared_state,
            "request_id": request_id,
            "target_state": target_state,
        },
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()


def create_policy_signature(secret, payload):
    """Authenticate one exact autonomous-policy session message."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    canonical = json.dumps(
        payload,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()


def create_ssl_context(cert_file: str, key_file: str):
    """Create SSL context for WSS (secure WebSocket)."""
    ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_context.load_cert_chain(cert_file, key_file)
    return ssl_context


class WebSocketServer:
    name = "websocket_server"

    def __init__(
        self,
        use_ssl: bool = True,
        cert_file: str = None,
        key_file: str = None,
        robot=None,
        camera_readers=None,
        action_secret=None,
        action_lock=None,
        local_only=False,
        monotonic_clock=None,
        quest_capture_command_path=None,
    ):
        self.connected = False
        self.last_observation = None
        self._observation_lock = threading.Lock()
        self._observation_owner = None
        self._observation_received_at = None
        self._last_consumed_input_metadata = None
        self._last_consumed_sequence = None
        self._input_counters = {
            "accepted": 0,
            "duplicate_or_stale": 0,
            "skipped": 0,
            "no_fresh": 0,
        }
        # Per-connection frame sequence.  The browser counter starts at zero
        # for each WebSocket; stale/duplicate packets are never accepted.
        self._controller_sequences = {}
        # Each forced re-arm gets a generation so an already-connected client
        # can be prompted exactly once, without a notification loop while a
        # policy session is still active.
        self._controller_rearm_generation = 0
        self._controller_rearm_notified = {}
        self._teleop_rearm_required = False
        self._input_loss_pending = False
        # B5 stale-action suppression: armed on every continuity-loss path
        # that sets require_rearm=True; while armed, stored owned frames have
        # their action pulse forced to 'none' at STORE time until an
        # action-free owned frame is observed.
        self._stale_action_suppressed = False
        self._stale_actions_suppressed_count = 0
        self._stale_action_suppress_announced = False
        self._rearm_reject_announced_generation = -1
        # WebSocket clients can explicitly end a normal UI session. Keep that
        # lifecycle state separate from a transport failure so intentional
        # release does not generate the controller-loss transition.
        self._intentional_disconnects = set()
        self._observation_clock = monotonic_clock or time.monotonic
        self._d1b_diagnostics_enabled = os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1"
        # Narrow Diagnostic Capture relay target: the EXISTING one-shot
        # command file the CLI poller already consumes. No new endpoint, no
        # new file, no new recorder, no new schema. Defaults to the repo
        # root file; the CLI passes its config-adjacent path explicitly.
        if quest_capture_command_path is None:
            quest_capture_command_path = (
                Path(__file__).resolve().parents[3] / ".quest_motion_capture_command.json"
            )
        self._quest_capture_command_path = Path(quest_capture_command_path)
        self._d1b_diagnostic_ring = DiagnosticRing() if self._d1b_diagnostics_enabled else None
        self.last_runtime_settings = None
        self.runtime_settings_revision = 0
        self.runtime_settings_defaults = None
        # Settings sent before ownership is established are staged per socket;
        # they become authoritative only when that same socket claims/rearms.
        self._pending_runtime_settings = {}
        self._runtime_settings_previous = {}
        self._dataset_state_lock = threading.Lock()
        self._dataset_state = {
            "configured": False,
            "recording": False,
            "finalized": False,
            "auto_return": True,
        }
        # Bounded, best-effort browser feedback. Events carry no motor
        # authority and are dropped on disconnect or queue pressure.
        self._haptic_event_lock = threading.Lock()
        self._haptic_events = deque(maxlen=32)
        self.robot = robot
        self.camera_readers = camera_readers if camera_readers is not None else {}
        self._configured_local_only = bool(local_only)
        self.local_only = self._configured_local_only
        self._action_secret = (
            action_secret.encode("utf-8")
            if isinstance(action_secret, str)
            else action_secret
        )
        if self._action_secret is not None and (
            not isinstance(self._action_secret, bytes)
            or len(self._action_secret) < 32
        ):
            raise ValueError("action_secret must contain at least 32 bytes")
        self._used_reset_requests = {}
        self._used_dataset_pose_requests = {}
        self._robot_action_lock = action_lock or threading.RLock()
        self._reset_callback = None
        self._reset_target_provider = None
        self._reset_active = False
        # A reset intentionally holds the robot-action lock while the arm
        # returns to its start pose. Controller packets can therefore wait in
        # the websocket receive loop long enough to look stale to the 30 Hz
        # teleop loop. Keep that intentional suppression distinct from a real
        # timeout, with a short post-reset grace period for the queued packet.
        self._reset_suppression_until = None
        self._dataset_pose_callback = None
        self._dataset_pose_active = False
        self._active_policy_session = None
        self._last_policy_timeout_session = None
        self._clock = time.time
        self._server = None
        self._loop = None
        self._thread = None
        self._ready_event = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._startup_error = None

        self.use_ssl = use_ssl
        self.ssl_context = None

        if cert_file is None:
            cert_file = Path("ssl_cert") / "server.crt"
        if key_file is None:
            key_file = Path("ssl_cert") / "server.key"

        if use_ssl and Path(cert_file).exists() and Path(key_file).exists():
            self.ssl_context = create_ssl_context(str(cert_file), str(key_file))
            print(f"✅ SSL enabled for WebSocket server")
        elif use_ssl:
            print(f"⚠️ SSL certificates not found at {cert_file}, {key_file}")
            print("   WebSocket server will run without SSL (ws://)")
            self.use_ssl = False

    @property
    def is_connected(self) -> bool:
        return self.connected

    def set_dataset_state(self, *, configured, recording, finalized, auto_return=None):
        """Publish the backend's authoritative recording lifecycle state."""
        with self._dataset_state_lock:
            self._dataset_state = {
                "configured": bool(configured),
                "recording": bool(recording),
                "finalized": bool(finalized),
            }
            if auto_return is not None:
                self._dataset_state["auto_return"] = bool(auto_return)
        if recording:
            # Recording and autonomous motor ownership are mutually exclusive.
            # This sends no motor command and also covers an external recording
            # transition that did not pass through the UI interlock.
            with self._robot_action_lock:
                self._release_policy_session_locked()

    def get_dataset_state(self):
        with self._dataset_state_lock:
            return dict(self._dataset_state)

    def publish_haptic_event(self, event) -> None:
        """Queue one optional browser haptic event for the active owner."""
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            return
        safe = {"event": event["event"][:32]}
        for key in ("kind", "pattern", "hand", "intensity", "depth_m", "joints"):
            value = event.get(key)
            if key in ("kind", "pattern", "hand"):
                if isinstance(value, str):
                    safe[key] = value[:32]
            elif key == "intensity":
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    continue
                safe[key] = min(1.0, max(0.0, float(value)))
            elif key == "depth_m":
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    continue
                safe[key] = min(10.0, max(0.0, float(value)))
            elif key == "joints" and isinstance(value, (list, tuple)):
                safe[key] = [str(item)[:64] for item in value[:12]]
        # Capture the owner token and queue atomically. This prevents an
        # owner change between the check and append from leaking stale pulses
        # to a later claimant.
        with self._observation_lock:
            owner = self._observation_owner
            if owner is None:
                return
            with self._haptic_event_lock:
                self._haptic_events.append((owner, safe))

    def _drain_haptic_events(self, websocket):
        with self._observation_lock:
            if self._observation_owner is not websocket:
                return []
            with self._haptic_event_lock:
                # Clear all queued entries: anything not owned by the current
                # claimant is stale and must not survive into a later claim.
                events = [
                    event for owner, event in self._haptic_events
                    if owner is websocket
                ]
                self._haptic_events.clear()
        return events

    def configure_reset(self, callback, target_provider):
        """Attach the existing controller reset without transferring robot ownership."""
        if not callable(callback) or not callable(target_provider):
            raise ValueError("Reset callback and target provider must be callable")
        self._reset_callback = callback
        self._reset_target_provider = target_provider

    def begin_reset_suppression(self):
        """Mark an intentional robot reset so stale input is not reported as loss."""
        with self._observation_lock:
            self._reset_active = True
            self._reset_suppression_until = None

    def end_reset_suppression(self):
        """End reset suppression, allowing genuine stale-input detection again."""
        with self._observation_lock:
            self._reset_active = False
            self._reset_suppression_until = (
                self._observation_clock() + CONTROLLER_INPUT_TIMEOUT_SECONDS
            )

    def _reset_loss_suppressed_locked(self, now):
        if self._reset_active:
            return True
        until = self._reset_suppression_until
        if until is None:
            return False
        if now < until:
            return True
        self._reset_suppression_until = None
        return False

    def configure_dataset_pose(self, callback):
        """Attach the AI-only dataset-pose transition callback."""
        if not callable(callback):
            raise ValueError("Dataset-pose callback must be callable")
        self._dataset_pose_callback = callback

    @staticmethod
    def _finite_state(values):
        if not isinstance(values, list) or len(values) != len(JOINT_ORDER):
            return None
        result = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            value = float(value)
            if not math.isfinite(value):
                return None
            result.append(value)
        return result

    @staticmethod
    def _fresh_robot_state(raw_observation):
        if not isinstance(raw_observation, dict):
            return None
        return WebSocketServer._finite_state(
            [raw_observation.get(key) for key in JOINT_ORDER]
        )

    def is_policy_active(self):
        with self._robot_action_lock:
            return self._active_policy_session is not None

    @staticmethod
    def _controller_packets(data):
        """Return hand packets from a sequenced FramePacket, else ``None``."""
        if not isinstance(data, dict) or "type" in data:
            return None
        sequence = data.get("sequence")
        if (
            isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or sequence < 0
        ):
            return None
        packets = []
        for side in ("left", "right"):
            packet = data.get(side)
            if packet is None:
                continue
            if not isinstance(packet, dict):
                return None
            # Trigger is part of the safety contract.  A missing trigger must
            # never be interpreted as neutral during re-arm and then default
            # to a full gripper command in the mapper.
            if not {"enabled", "pos", "rot", "trigger"}.issubset(packet):
                return None
            if not isinstance(packet.get("enabled"), bool):
                return None
            for field, size in (("pos", 3), ("rot", 4)):
                vector = packet.get(field)
                if (
                    not isinstance(vector, list)
                    or len(vector) != size
                    or any(
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(float(value))
                        for value in vector
                    )
                ):
                    return None
            rotation = packet["rot"]
            rotation_norm = math.hypot(*(float(value) for value in rotation))
            if not 0.5 <= rotation_norm <= 1.5:
                return None
            joystick = packet.get("joystickX")
            if (
                isinstance(joystick, bool)
                or not isinstance(joystick, (int, float))
                or not math.isfinite(float(joystick))
                or not -1.0 <= float(joystick) <= 1.0
            ):
                return None
            trigger = packet.get("trigger")
            if (
                isinstance(trigger, bool)
                or not isinstance(trigger, (int, float))
                or not math.isfinite(float(trigger))
                or not 0.0 <= float(trigger) <= 1.0
            ):
                return None
            # E1 precision is an OPTIONAL session-global mode flag (missing
            # in old captures/replay means OFF). A present non-bool value is
            # malformed under the same strict policy: reject the frame so
            # the rearm gate treats it as input loss. It is a mode flag, not
            # motion, so the neutral/rearm check below ignores it.
            if "precision" in packet and not isinstance(packet["precision"], bool):
                return None
            packets.append(packet)
        return packets or None

    @classmethod
    def _is_controller_observation(cls, data):
        return cls._controller_packets(data) is not None

    @classmethod
    def _is_neutral_controller_observation(cls, data):
        packets = cls._controller_packets(data)
        if not packets:
            return False
        for packet in packets:
            if packet.get("enabled") is not False:
                return False
            try:
                roll = float(packet.get("joystickX", 0.0) or 0.0)
            except (TypeError, ValueError):
                return False
            if not math.isfinite(roll) or abs(roll) >= CONTROLLER_INPUT_NEUTRAL_DEADZONE:
                return False
            try:
                trigger = float(packet["trigger"])
            except (TypeError, ValueError):
                return False
            if (
                not math.isfinite(trigger)
                or abs(trigger - CONTROLLER_TRIGGER_NEUTRAL)
                > CONTROLLER_TRIGGER_NEUTRAL_TOLERANCE
            ):
                return False
        return True

    def _clear_controller_input_locked(self, *, require_rearm, notify_loss, cause="unspecified"):
        had_input = (
            self.last_observation is not None
            or self._observation_owner is not None
        )
        # Capture loss-transition diagnostics BEFORE nulling the frame.
        if isinstance(self.last_observation, dict):
            last_sequence = self.last_observation.get("sequence")
        else:
            last_sequence = None
        frame_age_s = None
        if self._observation_received_at is not None:
            try:
                frame_age_s = self._observation_clock() - self._observation_received_at
            except Exception:
                frame_age_s = None
        self.last_observation = None
        self._observation_received_at = None
        self._last_consumed_input_metadata = None
        self._last_consumed_sequence = None
        self._runtime_settings_previous.pop(self._observation_owner, None)
        self._observation_owner = None
        # Runtime settings belong to the current session. Never restore a
        # prior owner's packet after release: a later claimant must provide a
        # fresh packet before any live setting can be applied.
        self.last_runtime_settings = None
        self._teleop_rearm_required = require_rearm
        with self._haptic_event_lock:
            self._haptic_events.clear()
        if require_rearm:
            self._controller_rearm_generation += 1
            # Any continuity loss arms stale-action suppression; it clears
            # only when an action-free owned frame is stored.
            self._stale_action_suppressed = True
            self._stale_action_suppress_announced = False
        if notify_loss and had_input:
            self._input_loss_pending = True
            seq_str = last_sequence if last_sequence is not None else "unknown"
            if isinstance(frame_age_s, (int, float)):
                age_str = f"{frame_age_s:.3f}"
            else:
                age_str = "unknown"
            get_logger().debug(
                f"input_loss.transition cause={cause} last_sequence={seq_str} "
                f"frame_age_s={age_str} rearm_required=true"
            )

    def clear_controller_input(self):
        """Clear teleoperation input without touching robot or camera state."""
        with self._observation_lock:
            self._clear_controller_input_locked(require_rearm=True, notify_loss=False, cause="teardown_clear")
            self._input_loss_pending = False
            self._reset_suppression_until = None

    def consume_input_loss_transition(self):
        """Consume the single transition generated by timeout/disconnect."""
        with self._observation_lock:
            pending = self._input_loss_pending
            self._input_loss_pending = False
            return pending

    def _store_controller_observation(self, data, websocket, receive_perf_ns=None, parsed_perf_ns=None):
        if not self._is_controller_observation(data):
            return False
        sequence = data["sequence"]
        # Policy and teleoperation share one motor-action lock.  Checking the
        # policy state under that lock, before taking the observation lock,
        # prevents a live WebXR socket from reclaiming input between policy
        # actions or while policy startup is clearing its old frame.
        with self._robot_action_lock:
            if self._active_policy_session is not None:
                return False
            with self._observation_lock:
                # Refresh after waiting for the robot-action lock. A reset can
                # intentionally block this receive path for several seconds;
                # retaining the pre-wait timestamp would make the freshly
                # accepted post-reset packet stale immediately.
                now = self._observation_clock()
                if websocket in self._intentional_disconnects:
                    return False
                if (
                    self._observation_owner is not None
                    and self._observation_received_at is not None
                    and now - self._observation_received_at >= CONTROLLER_INPUT_TIMEOUT_SECONDS
                ):
                    if not self._reset_loss_suppressed_locked(now):
                        self._clear_controller_input_locked(
                            require_rearm=True,
                            notify_loss=True,
                            cause="owner_frame_timeout",
                        )

                previous = self._controller_sequences.get(websocket)
                if previous is not None and sequence <= previous:
                    self._input_counters["duplicate_or_stale"] += 1
                    return False

                if self._teleop_rearm_required:
                    if not self._is_neutral_controller_observation(data):
                        if self._rearm_reject_announced_generation != self._controller_rearm_generation:
                            get_logger().debug(
                                f"rearm.gate decision=rejected_non_neutral generation={self._controller_rearm_generation}"
                            )
                            self._rearm_reject_announced_generation = self._controller_rearm_generation
                        return False
                    get_logger().debug(
                        "rearm.gate decision=neutral_accepted "
                        f"generation={self._controller_rearm_generation}"
                    )
                    self._observation_owner = websocket
                    self._teleop_rearm_required = False
                elif self._observation_owner is None:
                    self._observation_owner = websocket
                elif self._observation_owner is not websocket:
                    return False

                pending_settings = self._pending_runtime_settings.pop(websocket, None)
                if pending_settings is not None:
                    self._runtime_settings_previous[websocket] = self.last_runtime_settings
                    self.last_runtime_settings = pending_settings
                self._controller_sequences[websocket] = sequence
                self._controller_rearm_notified.pop(websocket, None)

                # B5: while stale-action suppression is armed, strip any
                # action pulse at STORE time (copy, never mutate in place).
                # Teleop is unaffected; only the discrete action is gated.
                # Suppression clears on the first stored action-free frame.
                action_value = data.get("action", "none") if isinstance(data, dict) else "none"
                if self._stale_action_suppressed:
                    if action_value in (None, "none"):
                        cleared_count = self._stale_actions_suppressed_count
                        self._stale_action_suppressed = False
                        self._stale_actions_suppressed_count = 0
                        get_logger().debug(
                            "rearm.gate decision=action_clear observed_action_free_frame=true "
                            f"stale_actions_suppressed={cleared_count} "
                            "fresh_actions_enabled=true"
                        )
                    else:
                        original_action = action_value
                        data = dict(data)
                        data["action"] = "none"
                        self._stale_actions_suppressed_count += 1
                        if not self._stale_action_suppress_announced:
                            print(
                                "rearm.gate decision=stale_action_suppressed "
                                f"action={original_action} stale_actions_suppressed=1"
                            )
                            self._stale_action_suppress_announced = True

                self.last_observation = data
                self._observation_received_at = now
                self._input_counters["accepted"] += 1
                if previous is not None and sequence > previous + 1:
                    self._input_counters["skipped"] += sequence - previous - 1
                # The first packet accepted after reset closes the grace
                # window; any later silence is a genuine controller timeout.
                self._reset_suppression_until = None
                # Background D1B collection: memory-only append whenever the
                # ring exists, independent of the explicit desktop session.
                if self._d1b_diagnostic_ring is not None:
                    accepted_perf_ns = time.perf_counter_ns()
                    try:
                        self._d1b_diagnostic_ring.append({
                            "kind": "receive_accept",
                            "sequence": sequence,
                            "receive_perf_ns": receive_perf_ns,
                            "parsed_perf_ns": parsed_perf_ns,
                            "accepted_perf_ns": accepted_perf_ns,
                            "receive_to_parse_ms": (
                                (parsed_perf_ns - receive_perf_ns) / 1_000_000.0
                                if isinstance(receive_perf_ns, int) and isinstance(parsed_perf_ns, int) else None
                            ),
                            "receive_to_accept_ms": (
                                (accepted_perf_ns - receive_perf_ns) / 1_000_000.0
                                if isinstance(receive_perf_ns, int) else None
                            ),
                        })
                    except Exception:
                        pass
                return True

    def _controller_rearm_notice_needed(self, websocket) -> bool:
        """Claim one re-arm notification for a live WebSocket client."""
        with self._observation_lock:
            if not self._teleop_rearm_required:
                return False
            generation = self._controller_rearm_generation
            if self._controller_rearm_notified.get(websocket) == generation:
                return False
            self._controller_rearm_notified[websocket] = generation
            return True

    def get_fresh_observation(self):
        """Return the active owner's latest frame, expiring stale input once."""
        now = self._observation_clock()
        with self._observation_lock:
            if self.last_observation is None or self._observation_owner is None:
                return None
            if (
                self._observation_received_at is None
                or now - self._observation_received_at >= CONTROLLER_INPUT_TIMEOUT_SECONDS
            ):
                if self._reset_loss_suppressed_locked(now):
                    return None
                self._clear_controller_input_locked(
                    require_rearm=True,
                    notify_loss=True,
                    cause="fresh_frame_timeout",
                )
                return None
            sequence = self.last_observation.get("sequence")
            fresh = sequence != self._last_consumed_sequence
            if not fresh:
                self._input_counters["no_fresh"] += 1
            self._last_consumed_sequence = sequence
            self._last_consumed_input_metadata = {
                "sequence": sequence,
                "received_at": self._observation_received_at,
                "consumed_at": now,
                "fresh": fresh,
            }
            return self.last_observation

    def get_last_consumed_input_metadata(self):
        """Return server-clock metadata for the most recent consumed packet."""
        with self._observation_lock:
            if self._last_consumed_input_metadata is None:
                return None
            metadata = dict(self._last_consumed_input_metadata)
        received_at = metadata.get("received_at")
        consumed_at = metadata.get("consumed_at")
        if isinstance(received_at, (int, float)) and isinstance(consumed_at, (int, float)):
            metadata["receive_age_s"] = max(0.0, consumed_at - received_at)
        else:
            metadata["receive_age_s"] = None
        return metadata

    def get_input_counters(self):
        """Return bounded receive/consume counters for passive telemetry."""
        with self._observation_lock:
            return dict(self._input_counters)

    def get_d1b_diagnostic_snapshot(self):
        ring = self._d1b_diagnostic_ring
        return ring.snapshot() if ring is not None else []

    def get_d1b_diagnostic_count(self):
        """Return the receive-ring length without copying records."""
        ring = self._d1b_diagnostic_ring
        if ring is None:
            return 0
        try:
            return len(ring)
        except Exception:
            return 0

    def _release_controller_input(self, websocket, *, intentional=False):
        with self._observation_lock:
            # A socket that never claimed ownership may still have staged
            # startup preferences; discard them when its lifecycle ends.
            self._pending_runtime_settings.pop(websocket, None)
            self._runtime_settings_previous.pop(websocket, None)
            # Final transport close, including a socket whose ownership was
            # already cleared by timeout, ends this sequence namespace.
            self._controller_sequences.pop(websocket, None)
            self._controller_rearm_notified.pop(websocket, None)
            if self._observation_owner is not websocket:
                return False
            if intentional:
                self._intentional_disconnects.add(websocket)
                self._input_loss_pending = False
            self._clear_controller_input_locked(
                require_rearm=True,
                notify_loss=not intentional,
                cause="socket_release",
            )
            return True

    def set_runtime_settings_defaults(self, settings) -> None:
        """Publish authoritative live settings to newly joined WebXR clients."""
        if not isinstance(settings, Mapping):
            return
        with self._observation_lock:
            self._merge_runtime_settings_defaults_locked(settings)

    def _handle_d3_probe(self, data, receive_perf_ns):
        """Reply to an NTP-style browser↔server clock probe.

        Diagnostic-only: no ownership gate, no rearm/sequence interaction, no
        ack beyond the pong. Malformed payloads (or disabled diagnostics)
        produce no reply (optional DEBUG) and no state change. Returns the
        pong dict, or None when no reply should be sent.
        """
        if not self._d1b_diagnostics_enabled:
            return None
        probe_id = data.get("probe_id") if isinstance(data, Mapping) else None
        if not isinstance(probe_id, str) or not 1 <= len(probe_id) <= 64:
            get_logger().debug("d3.probe ignored malformed probe_id=%r", probe_id)
            return None
        t1 = data.get("t1_perf_ms") if isinstance(data, Mapping) else None
        if isinstance(t1, bool) or not isinstance(t1, (int, float)) or not math.isfinite(t1):
            get_logger().debug("d3.probe ignored malformed t1_perf_ms=%r", t1)
            return None
        if not isinstance(receive_perf_ns, int):
            get_logger().debug("d3.probe ignored without receive timestamp")
            return None
        try:
            t3_perf_ns = time.perf_counter_ns()
        except Exception:
            return None
        if not isinstance(t3_perf_ns, int):
            return None
        return {
            "type": "d3_pong",
            "probe_id": probe_id,
            "t2_perf_ns": receive_perf_ns,
            "t3_perf_ns": t3_perf_ns,
        }

    def publish_teleop_telemetry(self, telemetry) -> bool:
        """Broadcast server-computed teleop telemetry to the current owner.

        The payload reuses the already-computed ``teleop_metrics`` window
        (same fields the desktop log line uses: target/actual/work,
        jitter_p95, overruns ``2/100`` form via overruns+cycle_count, quest
        age, ik/robot_read/robot_send/command_path) plus the capture status
        from the single ``QuestMotionCapture`` instance. Emission is owned
        by the teleop loop at its <=1 Hz metrics cadence; this method only
        forwards. Fail closed: returns False and sends nothing while
        Debug/diagnostics is off or no owner exists. No second timing
        computation happens here or in JS.
        """
        if not self._d1b_diagnostics_enabled:
            return False
        if not isinstance(telemetry, Mapping):
            return False
        with self._observation_lock:
            websocket = self._observation_owner
        if websocket is None:
            return False
        message = {"type": "teleop_telemetry", **dict(telemetry)}
        loop = self._loop
        send = getattr(websocket, "send", None)
        if loop is not None and loop.is_running() and callable(send):
            asyncio.run_coroutine_threadsafe(send(json.dumps(message, allow_nan=False)), loop)
            return True
        return False

    def _write_quest_capture_command(self, enabled: bool) -> bool:
        """Atomically write the EXISTING capture command file.

        Mirrors the supervisor writer semantics exactly (tmp sibling +
        atomic replace, ``{enabled, requested_at}``); the existing CLI
        poller consumes it and drives the single ``QuestMotionCapture``.
        """
        command = {"enabled": bool(enabled), "requested_at": time.time()}
        temporary = self._quest_capture_command_path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(command), encoding="utf-8")
            temporary.replace(self._quest_capture_command_path)
        except OSError:
            return False
        return True

    def _accept_teleop_capture(self, data, websocket) -> bool:
        """Validate a narrow Diagnostic Capture relay request.

        Fail closed: rejects (False) when Debug/diagnostics is off, when
        ``enabled`` is not exactly a bool, or when another page owns the
        live session (same owner gating as runtime_settings). Debug Mode
        never auto-starts capture; capture defaults OFF; Stop drives the
        existing recorder off via the existing poller.
        """
        if not self._d1b_diagnostics_enabled:
            return False
        if not isinstance(data, Mapping):
            return False
        if "enabled" not in data or not isinstance(data.get("enabled"), bool):
            return False
        with self._observation_lock:
            if self._observation_owner is not None and self._observation_owner is not websocket:
                return False
        return self._write_quest_capture_command(bool(data.get("enabled")))

    def publish_runtime_settings_state(self, *, increment_revision: bool = False) -> None:
        """Broadcast authoritative runtime clamps to the current owner."""
        with self._observation_lock:
            if increment_revision:
                self.runtime_settings_revision += 1
            revision = self.runtime_settings_revision
            authoritative = dict(self.runtime_settings_defaults or {})
            websocket = self._observation_owner
        if websocket is None:
            return
        message = {
            "type": "runtime_settings_state",
            "revision": revision,
            **authoritative,
        }
        loop = self._loop
        send = getattr(websocket, "send", None)
        if loop is not None and loop.is_running() and callable(send):
            asyncio.run_coroutine_threadsafe(send(json.dumps(message)), loop)

    def _merge_runtime_settings_defaults_locked(self, settings) -> None:
        """Merge authoritative live fields; caller holds observation lock."""
        if not isinstance(settings, Mapping):
            return
        defaults = dict(self.runtime_settings_defaults or {})
        for key in (
            "workspace_scale",
            "gripper_trigger_mode",
            "motion_smoothing",
            "gripper_speed_mode",
            "wrist_roll_speed_mode",
            "joint_movement_clamp",
            "joint_movement_clamp_custom_deg",
            "end_effector_movement_clamp",
            "end_effector_movement_clamp_custom_cm",
            "natural_wrist_arc",
            "control_scheme",
            "control_bindings",
        ):
            if key in settings:
                if key == "control_scheme":
                    # Unknown schemes stay conservative (-> Standard).
                    defaults[key] = normalize_control_scheme(settings[key])
                elif key == "control_bindings":
                    # The stored draft rides through conservatively
                    # normalized (semantic drafts preserved; the EFFECTIVE
                    # config falls back to Standard at apply time).
                    stored = normalize_control_bindings(settings[key])
                    defaults[key] = (
                        dict(stored)
                        if stored is not None
                        else standard_control_bindings()
                    )
                else:
                    defaults[key] = settings[key]
        self.runtime_settings_defaults = defaults or None

    _merge_runtime_clamp_defaults_locked = _merge_runtime_settings_defaults_locked

    def _accept_runtime_settings(self, data, websocket) -> bool:
        """Validate settings and restrict them to the active teleop owner.

        Startup is intentionally allowed before the first controller frame:
        the browser sends its preferences immediately after connecting. Once
        ownership exists, another connected page cannot alter the live control
        scale, smoothing, or gripper behavior.
        """
        with self._observation_lock:
            if self._observation_owner is not None and self._observation_owner is not websocket:
                return False

        workspace_scale = data.get("workspace_scale")
        gripper_trigger_mode = data.get("gripper_trigger_mode")
        motion_smoothing = data.get("motion_smoothing", "Off")
        gripper_speed_mode = data.get("gripper_speed_mode")
        wrist_roll_speed_mode = data.get("wrist_roll_speed_mode")
        # The abandoned wrist_pivot_compensation key is ignored when present
        # (graceful old-client tolerance); it is never validated, stored, or
        # forwarded.  A stray shelved reduced key is likewise ignored.
        natural_wrist_arc = normalize_natural_wrist_arc(
            data.get(
                "natural_wrist_arc",
                (self.runtime_settings_defaults or {}).get("natural_wrist_arc", "Off"),
            )
        )
        # B7 strict edge: an explicitly provided scheme must be a known
        # option; anything else rejects the whole message outright (no
        # silent coercion to "Standard" here -- conservative Standard
        # applies at load/runtime edges instead).  A missing key falls back
        # to the authoritative default.  Bindings must be a Mapping with
        # known input keys and string values; semantic validity is NOT
        # required (invalid Custom drafts are storable/transportable, the
        # EFFECTIVE config falls back to Standard at apply time).  Wrong
        # types reject the whole message.
        if "control_scheme" in data and data.get("control_scheme") not in CONTROL_SCHEME_OPTIONS:
            print(f"⚠️ Ignored invalid runtime settings message: {data}")
            return False
        control_scheme = normalize_control_scheme(
            data.get(
                "control_scheme",
                (self.runtime_settings_defaults or {}).get("control_scheme", "Standard"),
            )
        )
        if "control_bindings" in data:
            raw_bindings = data.get("control_bindings")
            if (
                raw_bindings is None
                or isinstance(raw_bindings, bool)
                or not isinstance(raw_bindings, Mapping)
            ):
                print(f"⚠️ Ignored invalid runtime settings message: {data}")
                return False
            try:
                binding_items = list(raw_bindings.items())
            except (AttributeError, TypeError, ValueError):
                print(f"⚠️ Ignored invalid runtime settings message: {data}")
                return False
            for input_id, action_id in binding_items:
                if input_id not in CONTROL_INPUT_IDS or not isinstance(
                    action_id, str
                ):
                    print(f"⚠️ Ignored invalid runtime settings message: {data}")
                    return False
            stored_bindings = normalize_control_bindings(raw_bindings)
            control_bindings = (
                dict(stored_bindings)
                if stored_bindings is not None
                else standard_control_bindings()
            )
        else:
            stored_bindings = normalize_control_bindings(
                (self.runtime_settings_defaults or {}).get("control_bindings")
            )
            control_bindings = (
                dict(stored_bindings)
                if stored_bindings is not None
                else standard_control_bindings()
            )
        valid_smoothing_presets = (
            "Off", "Light", "Balanced", "Smooth", "Very Smooth"
        )
        # E1: unknown speed spellings coerce conservatively to Normal via
        # the canonical tables (gripper Slow=0.625/Normal=1.25/Fast=1.875
        # and wrist Slow=1.125/Normal=1.5/Fast=1.875 scales). A missing key
        # stays missing so the stored default survives partial packets.
        if gripper_speed_mode is not None:
            gripper_speed_mode = normalize_gripper_speed_mode(gripper_speed_mode)
        if wrist_roll_speed_mode is not None:
            wrist_roll_speed_mode = normalize_wrist_roll_speed_mode(wrist_roll_speed_mode)

        if (
            workspace_scale not in ("1:1 (Normal)", "2:1 (Delicate)")
            or gripper_trigger_mode not in (
                "Press Trigger to Close", "Press Trigger to Open"
            )
            or motion_smoothing not in valid_smoothing_presets
            or natural_wrist_arc not in ("On", "Off")
        ):
            print(f"⚠️ Ignored invalid runtime settings message: {data}")
            return False

        # Clamp values are optional for backwards-compatible WebXR clients,
        # but when present they travel with the same owner-scoped packet.
        for key in ("joint_movement_clamp", "end_effector_movement_clamp"):
            if key in data and data[key] not in _CLAMP_MODES:
                return False
        for key, lower, upper in (
            ("joint_movement_clamp_custom_deg", _CUSTOM_DEG_MIN, _CUSTOM_DEG_MAX),
            ("end_effector_movement_clamp_custom_cm", _CUSTOM_CM_MIN, _CUSTOM_CM_MAX),
        ):
            if key in data:
                value = data[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return False
                if not math.isfinite(float(value)) or not lower <= float(value) <= upper:
                    return False

        runtime_dict = {
            "workspace_scale": workspace_scale,
            "gripper_trigger_mode": gripper_trigger_mode,
            "motion_smoothing": motion_smoothing,
            "natural_wrist_arc": natural_wrist_arc,
            "control_scheme": control_scheme,
            "control_bindings": control_bindings,
        }
        if gripper_speed_mode is not None:
            runtime_dict["gripper_speed_mode"] = gripper_speed_mode
        if wrist_roll_speed_mode is not None:
            runtime_dict["wrist_roll_speed_mode"] = wrist_roll_speed_mode
        for key in (
            "joint_movement_clamp",
            "joint_movement_clamp_custom_deg",
            "end_effector_movement_clamp",
            "end_effector_movement_clamp_custom_cm",
        ):
            if key in data:
                runtime_dict[key] = data[key]
        with self._observation_lock:
            if self._observation_owner is not None and self._observation_owner is not websocket:
                return False
            if self._observation_owner is websocket:
                # One in-flight update per owner keeps ACK ordering explicit;
                # the prior applied packet remains available for rollback.
                if websocket in self._runtime_settings_previous:
                    return False
                self._runtime_settings_previous[websocket] = self.last_runtime_settings
                self.last_runtime_settings = runtime_dict
            else:
                self._pending_runtime_settings[websocket] = runtime_dict
        return True

    def acknowledge_runtime_settings(
        self, websocket, *, applied: bool, reason=None, expected_settings=None
    ) -> bool:
        """Finalize one owner-scoped settings update after controller apply."""
        with self._observation_lock:
            if self._observation_owner is not websocket:
                return False
            if websocket not in self._runtime_settings_previous:
                return False
            if isinstance(expected_settings, Mapping):
                current = self.last_runtime_settings or {}
                for key in (
                    "workspace_scale", "gripper_trigger_mode", "motion_smoothing",
                    "gripper_speed_mode", "wrist_roll_speed_mode",
                    "joint_movement_clamp",
                    "joint_movement_clamp_custom_deg", "end_effector_movement_clamp",
                    "end_effector_movement_clamp_custom_cm",
                    "natural_wrist_arc",
                    "control_scheme",
                    "control_bindings",
                ):
                    if key in expected_settings:
                        expected_value = expected_settings[key]
                        current_value = current.get(key)
                        if key == "control_scheme":
                            expected_value = normalize_control_scheme(expected_value)
                            current_value = normalize_control_scheme(current_value)
                        elif key == "control_bindings":
                            # Compare conservatively normalized drafts so an
                            # accepted draft acks against the stored draft
                            # instead of forcing a rollback.
                            expected_value = normalize_control_bindings(expected_value)
                            current_value = normalize_control_bindings(current_value)
                        if current_value != expected_value:
                            return False
            previous = self._runtime_settings_previous.pop(websocket)
            if applied:
                self._merge_runtime_clamp_defaults_locked(self.last_runtime_settings)
                self.runtime_settings_revision += 1
            else:
                self.last_runtime_settings = previous
            revision = self.runtime_settings_revision
            authoritative = dict(self.runtime_settings_defaults or {})
        message = {
            "type": "runtime_settings_ack",
            "accepted": bool(applied),
            "revision": revision,
            "reason": None if applied else (reason or "runtime_settings_apply_failed"),
            **authoritative,
        }
        loop = self._loop
        send = getattr(websocket, "send", None)
        if loop is not None and loop.is_running() and callable(send):
            asyncio.run_coroutine_threadsafe(send(json.dumps(message)), loop)
        return True

    @staticmethod
    def _policy_error(code, message, session_id=None, commands=0):
        response = {
            "type": "policy_error",
            "code": code,
            "message": message,
            "motor_commands_sent": commands,
        }
        if session_id is not None:
            response["session_id"] = session_id
        return response

    def _release_policy_session_locked(self, websocket=None):
        active = self._active_policy_session
        if active is None or (
            websocket is not None and active.get("owner") is not websocket
        ):
            return False
        self._active_policy_session = None
        self.local_only = self._configured_local_only
        # Never resume teleoperation from the last pose packet seen before policy mode.
        with self._observation_lock:
            self._clear_controller_input_locked(require_rearm=True, notify_loss=True, cause="policy_handoff")
        return True

    def _expire_policy_session_locked(self, websocket=None):
        active = self._active_policy_session
        if active is None or (
            websocket is not None and active.get("owner") is not websocket
        ):
            return None
        now = self._observation_clock()
        if now - active["last_activity"] < POLICY_SESSION_TIMEOUT_SECONDS:
            return None
        session_id = active["session_id"]
        self._last_policy_timeout_session = session_id
        self._release_policy_session_locked(websocket)
        return session_id

    def _start_policy_session(self, data, websocket):
        if not self._action_secret:
            return self._policy_error(
                "policy_protocol_disabled", "Policy execution is not enabled"
            )
        if set(data) != POLICY_START_KEYS:
            return self._policy_error(
                "invalid_policy_start", "Policy start has missing or unexpected fields"
            )
        session_id = data.get("session_id")
        issued_at = data.get("issued_at")
        signature = data.get("signature")
        if (
            not isinstance(session_id, str)
            or not REQUEST_ID_PATTERN.fullmatch(session_id)
            or isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or not math.isfinite(float(issued_at))
            or not isinstance(signature, str)
        ):
            return self._policy_error(
                "invalid_policy_start", "Policy start fields are invalid", session_id
            )
        payload = {
            "issued_at": float(issued_at),
            "session_id": session_id,
            "type": "start_policy",
        }
        expected = create_policy_signature(self._action_secret, payload)
        if not hmac.compare_digest(expected, signature):
            return self._policy_error(
                "policy_start_unauthorized", "Policy start signature is invalid", session_id
            )
        now = self._clock()
        if (
            float(issued_at) < now - GRIPPER_REQUEST_TTL_SECONDS
            or float(issued_at) > now + GRIPPER_REQUEST_FUTURE_TOLERANCE_SECONDS
        ):
            return self._policy_error(
                "policy_start_expired", "Policy start authorization expired", session_id
            )
        if self.get_dataset_state().get("recording"):
            return self._policy_error(
                "policy_blocked_while_recording",
                "Save or discard the active episode before starting policy control",
                session_id,
            )
        with self._robot_action_lock:
            if self.robot is None:
                return self._policy_error(
                    "robot_not_connected", "Robot not connected", session_id
                )
            self._active_policy_session = {
                "session_id": session_id,
                "owner": websocket,
                "next_sequence": 0,
                "started_at": now,
                "last_activity": self._observation_clock(),
            }
            self._last_policy_timeout_session = None
            self.local_only = True
            with self._observation_lock:
                self._clear_controller_input_locked(require_rearm=True, notify_loss=True, cause="policy_handoff")
        return {
            "type": "policy_started",
            "status": "ok",
            "session_id": session_id,
            "motor_commands_sent": 0,
        }

    def _execute_policy_action(self, data, websocket):
        # One signed request produces at most one motor command. The backend
        # owns the motor call and releases the policy session on protocol or
        # transport loss; a network client never owns a free-running actuator.
        if set(data) != POLICY_ACTION_KEYS:
            return self._policy_error(
                "invalid_policy_action", "Policy action has missing or unexpected fields"
            )
        session_id = data.get("session_id")
        sequence = data.get("sequence")
        signature = data.get("signature")
        action = self._finite_target_action(data.get("action"))
        with self._robot_action_lock:
            active = self._active_policy_session
            if (
                active is None
                or active.get("owner") is not websocket
                or active.get("session_id") != session_id
            ):
                if session_id == self._last_policy_timeout_session:
                    return self._policy_error(
                        "policy_session_timeout",
                        "Policy session timed out; start a fresh session",
                        session_id,
                    )
                return self._policy_error(
                    "policy_session_mismatch",
                    "No matching active policy session",
                    session_id,
                )
            if self._expire_policy_session_locked(websocket) is not None:
                return self._policy_error(
                    "policy_session_timeout",
                    "Policy session timed out; start a fresh session",
                    session_id,
                )
            if (
                isinstance(sequence, bool)
                or not isinstance(sequence, int)
                or sequence != active["next_sequence"]
                or action is None
                or not isinstance(signature, str)
            ):
                self._release_policy_session_locked(websocket)
                return self._policy_error(
                    "invalid_policy_action",
                    "Policy action, sequence, or joint values are invalid; policy stopped",
                    session_id,
                )
            payload = {
                "action": action,
                "sequence": sequence,
                "session_id": session_id,
                "type": "policy_action",
            }
            expected = create_policy_signature(self._action_secret, payload)
            if not hmac.compare_digest(expected, signature):
                self._release_policy_session_locked(websocket)
                return self._policy_error(
                    "policy_action_unauthorized",
                    "Policy action signature is invalid; policy stopped",
                    session_id,
                )
            if self.get_dataset_state().get("recording"):
                self._release_policy_session_locked(websocket)
                return self._policy_error(
                    "policy_blocked_while_recording",
                    "Recording became active; policy stopped",
                    session_id,
                )
            # Consume the sequence before dispatch. A lost acknowledgement must
            # never cause an automatic retry of an action with unknown outcome.
            active["next_sequence"] += 1
            active["last_activity"] = self._observation_clock()
            try:
                self.robot.send_action(action)
            except Exception:
                self._release_policy_session_locked(websocket)
                return self._policy_error(
                    "policy_action_result_unknown",
                    "Motor result is unknown; policy stopped",
                    session_id,
                    commands="unknown",
                )
        return {
            "type": "policy_action_sent",
            "status": "ok",
            "session_id": session_id,
            "sequence": sequence,
            "motor_commands_sent": 1,
        }

    def _stop_policy_session(self, data, websocket):
        if set(data) != POLICY_STOP_KEYS:
            return self._policy_error(
                "invalid_policy_stop", "Policy stop has missing or unexpected fields"
            )
        session_id = data.get("session_id")
        sequence = data.get("sequence")
        signature = data.get("signature")
        with self._robot_action_lock:
            active = self._active_policy_session
            if (
                active is None
                or active.get("owner") is not websocket
                or active.get("session_id") != session_id
            ):
                return self._policy_error(
                    "policy_session_mismatch",
                    "No matching active policy session",
                    session_id,
                )
            payload = {
                "sequence": sequence,
                "session_id": session_id,
                "type": "stop_policy",
            }
            expected = create_policy_signature(self._action_secret, payload)
            if (
                isinstance(sequence, bool)
                or not isinstance(sequence, int)
                or sequence != active["next_sequence"]
                or not isinstance(signature, str)
                or not hmac.compare_digest(expected, signature)
            ):
                return self._policy_error(
                    "invalid_policy_stop", "Policy stop authorization is invalid", session_id
                )
            self._release_policy_session_locked(websocket)
        return {
            "type": "policy_stopped",
            "status": "ok",
            "session_id": session_id,
            "motor_commands_sent": 0,
        }

    def _dataset_pose_preview(self, data):
        if self.robot is None or self._dataset_pose_callback is None:
            return self._supervised_step_error(
                "dataset_pose_unavailable", "Dataset-pose movement is unavailable"
            )
        if set(data) != DATASET_POSE_PREVIEW_KEYS:
            return self._supervised_step_error(
                "invalid_dataset_pose_preview", "Dataset-pose preview is invalid"
            )
        target = self._finite_state(data.get("target_state"))
        digest = data.get("dataset_digest")
        if target is None or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return self._supervised_step_error(
                "invalid_dataset_pose_preview", "Dataset target or digest is invalid"
            )
        if self.get_dataset_state().get("recording"):
            return self._supervised_step_error(
                "dataset_pose_blocked_while_recording",
                "Save or discard the active episode before moving the robot",
            )
        with self._robot_action_lock:
            try:
                current = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                current = None
            if current is None:
                return self._supervised_step_error(
                    "dataset_pose_state_unavailable", "Current robot state is unavailable"
                )
        return {
            "type": "dataset_pose_preview",
            "status": "ok",
            "current_state": current,
            "target_state": target,
            "dataset_digest": digest,
            "max_delta": max(abs(a - b) for a, b in zip(current, target)),
            "motor_commands_sent": 0,
        }

    def _execute_dataset_pose_request(self, data):
        if not self._action_secret or self._dataset_pose_callback is None:
            return self._supervised_step_error(
                "dataset_pose_protocol_disabled", "Dataset-pose movement is unavailable"
            )
        if set(data) != DATASET_POSE_REQUEST_KEYS:
            return self._supervised_step_error(
                "invalid_dataset_pose_request", "Dataset-pose request fields are invalid"
            )
        request_id = data.get("request_id")
        issued_at = data.get("issued_at")
        digest = data.get("dataset_digest")
        prepared = self._finite_state(data.get("prepared_state"))
        target = self._finite_state(data.get("target_state"))
        if (
            not isinstance(request_id, str)
            or not REQUEST_ID_PATTERN.fullmatch(request_id)
            or isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or not math.isfinite(float(issued_at))
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or prepared is None
            or target is None
        ):
            return self._supervised_step_error(
                "invalid_dataset_pose_request", "Dataset-pose request is invalid", request_id
            )
        issued_at = float(issued_at)
        expected = create_dataset_pose_signature(
            self._action_secret, request_id, issued_at, prepared, target, digest
        )
        signature = data.get("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
            return self._supervised_step_error(
                "dataset_pose_authorization_failed", "Dataset-pose authorization failed", request_id
            )
        now = self._clock()
        if not -GRIPPER_REQUEST_FUTURE_TOLERANCE_SECONDS <= now - issued_at <= GRIPPER_REQUEST_TTL_SECONDS:
            return self._supervised_step_error(
                "dataset_pose_request_expired", "Confirmed dataset-pose request expired", request_id
            )
        if self.get_dataset_state().get("recording"):
            return self._supervised_step_error(
                "dataset_pose_blocked_while_recording",
                "Save or discard the active episode before moving the robot",
                request_id,
            )
        with self._robot_action_lock:
            oldest = now - GRIPPER_REQUEST_TTL_SECONDS
            self._used_dataset_pose_requests = {
                key: timestamp
                for key, timestamp in self._used_dataset_pose_requests.items()
                if timestamp >= oldest
            }
            if request_id in self._used_dataset_pose_requests:
                return self._supervised_step_error(
                    "dataset_pose_request_replayed", "Dataset-pose request was already consumed", request_id
                )
            try:
                fresh = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                fresh = None
            if fresh is None or max(abs(a - b) for a, b in zip(fresh, prepared)) > MAX_PREPARED_STATE_CHANGE:
                return self._supervised_step_error(
                    "prepared_state_stale", "Robot state changed after confirmation", request_id
                )
            self._used_dataset_pose_requests[request_id] = now
            self._dataset_pose_active = True
            try:
                self._dataset_pose_callback(dict(zip(JOINT_ORDER, target)))
                after = self._fresh_robot_state(self.robot.get_observation())
                if after is None:
                    raise RuntimeError("after-state unavailable")
            except Exception as exc:
                self._dataset_pose_active = False
                return {
                    "type": "error",
                    "code": "dataset_pose_result_unknown",
                    "message": f"Dataset-pose result is unknown: {type(exc).__name__}",
                    "request_id": request_id,
                    "motor_commands_sent": "unknown_sequence",
                }
            self._dataset_pose_active = False
        return {
            "type": "dataset_pose_completed",
            "status": "ok",
            "request_id": request_id,
            "target_state": target,
            "after_state": after,
            "max_target_error": max(abs(a - b) for a, b in zip(after, target)),
            "motor_commands_sent": "bounded_soft_transition",
        }

    def _reset_target_state(self):
        if self._reset_target_provider is None:
            return None
        try:
            raw_target = self._reset_target_provider()
        except Exception:
            return None
        if not isinstance(raw_target, dict):
            return None
        return self._finite_state([raw_target.get(key) for key in JOINT_ORDER])

    def _reset_preview(self):
        if self.robot is None or self._reset_callback is None:
            return self._supervised_step_error(
                "reset_unavailable", "Server-start pose reset is not available"
            )
        if self.get_dataset_state().get("recording"):
            return self._supervised_step_error(
                "reset_blocked_while_recording",
                "Save or discard the active episode before resetting",
            )
        with self._robot_action_lock:
            try:
                current = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                current = None
            target = self._reset_target_state()
            if current is None or target is None:
                return self._supervised_step_error(
                    "reset_preview_unavailable",
                    "Current or server-start pose could not be read",
                )
            return {
                "type": "reset_preview",
                "status": "ok",
                "current_state": current,
                "target_state": target,
                "max_delta": max(abs(a - b) for a, b in zip(current, target)),
                "motor_commands_sent": 0,
            }

    def _execute_reset_request(self, data):
        if not self._action_secret or self._reset_callback is None:
            return self._supervised_step_error(
                "reset_protocol_disabled", "Server-start pose reset is not enabled"
            )
        if set(data) != RESET_REQUEST_KEYS:
            return self._supervised_step_error(
                "invalid_reset_request", "Reset request fields are invalid"
            )
        request_id = data.get("request_id")
        issued_at = data.get("issued_at")
        if (
            not isinstance(request_id, str)
            or not REQUEST_ID_PATTERN.fullmatch(request_id)
            or isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or not math.isfinite(float(issued_at))
        ):
            return self._supervised_step_error(
                "invalid_reset_request", "Reset request ID or timestamp is invalid"
            )
        issued_at = float(issued_at)
        prepared = self._finite_state(data.get("prepared_state"))
        target = self._finite_state(data.get("target_state"))
        if prepared is None or target is None:
            return self._supervised_step_error(
                "invalid_reset_request", "Reset states must contain six finite values"
            )
        try:
            expected = create_reset_signature(
                self._action_secret, request_id, issued_at, prepared, target
            )
        except (TypeError, ValueError):
            return self._supervised_step_error(
                "invalid_reset_request", "Reset request could not be signed"
            )
        signature = data.get("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(
            signature, expected
        ):
            return self._supervised_step_error(
                "reset_authorization_failed", "Reset authorization failed", request_id
            )
        now = self._clock()
        age = now - issued_at
        if (
            age < -GRIPPER_REQUEST_FUTURE_TOLERANCE_SECONDS
            or age > GRIPPER_REQUEST_TTL_SECONDS
        ):
            return self._supervised_step_error(
                "reset_request_expired", "Confirmed reset has expired", request_id
            )
        if self.get_dataset_state().get("recording"):
            return self._supervised_step_error(
                "reset_blocked_while_recording",
                "Save or discard the active episode before resetting",
                request_id,
            )

        with self._robot_action_lock:
            if self.get_dataset_state().get("recording"):
                return self._supervised_step_error(
                    "reset_blocked_while_recording",
                    "Save or discard the active episode before resetting",
                    request_id,
                )
            oldest = now - GRIPPER_REQUEST_TTL_SECONDS
            self._used_reset_requests = {
                key: timestamp
                for key, timestamp in self._used_reset_requests.items()
                if timestamp >= oldest
            }
            if request_id in self._used_reset_requests:
                return self._supervised_step_error(
                    "reset_request_replayed",
                    "This reset request has already been consumed",
                    request_id,
                )
            if self._reset_active:
                return self._supervised_step_error(
                    "motor_interlock_active",
                    "Another motor operation is active",
                    request_id,
                )
            try:
                fresh = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                fresh = None
            fresh_target = self._reset_target_state()
            if fresh is None or fresh_target is None:
                return self._supervised_step_error(
                    "reset_state_unavailable",
                    "Fresh current or server-start pose could not be read",
                    request_id,
                )
            if max(abs(a - b) for a, b in zip(fresh, prepared)) > MAX_PREPARED_STATE_CHANGE:
                return self._supervised_step_error(
                    "prepared_state_stale",
                    "Robot state changed after reset confirmation",
                    request_id,
                )
            if max(abs(a - b) for a, b in zip(fresh_target, target)) > 1e-6:
                return self._supervised_step_error(
                    "reset_target_changed",
                    "Server-start pose changed after confirmation",
                    request_id,
                )
            self._used_reset_requests[request_id] = now
            self.begin_reset_suppression()
            get_logger().debug(
                f"reset.requested trigger=server_execute_reset request_id={request_id or 'unknown'} "
                f"recording={self.get_dataset_state().get('recording')}"
            )
            try:
                self._reset_callback()
                after = self._fresh_robot_state(self.robot.get_observation())
                if after is None:
                    raise RuntimeError("after-state unavailable")
            except Exception as exc:
                self.end_reset_suppression()
                return {
                    "type": "error",
                    "code": "reset_result_unknown",
                    "message": f"Reset result is unknown: {type(exc).__name__}",
                    "request_id": request_id,
                    "motor_commands_sent": "unknown_sequence",
                }
            self.end_reset_suppression()
            return {
                "type": "reset_completed",
                "status": "ok",
                "request_id": request_id,
                "target_state": target,
                "after_state": after,
                "max_target_error": max(abs(a - b) for a, b in zip(after, target)),
                "motor_commands_sent": "bounded_soft_reset_sequence",
            }

    @staticmethod
    def _supervised_step_error(code, message, request_id=None):
        response = {
            "type": "error",
            "code": code,
            "message": message,
            "motor_commands_sent": 0,
        }
        if request_id is not None:
            response["request_id"] = request_id
        return response

    @staticmethod
    def _finite_target_action(value):
        if not isinstance(value, dict) or set(value) != set(JOINT_ORDER):
            return None
        result = {}
        for key in JOINT_ORDER:
            item = value.get(key)
            if (
                isinstance(item, bool)
                or not isinstance(item, (int, float))
                or not math.isfinite(float(item))
            ):
                return None
            result[key] = float(item)
        return result





    async def on_observation_received(self, websocket):
        def remote_is_allowed():
            remote = getattr(websocket, "remote_address", None)
            host = remote[0] if isinstance(remote, tuple) and remote else None
            return not self.local_only or host in {"127.0.0.1", "::1", "localhost"}

        if not remote_is_allowed():
            await websocket.close(
                code=1008, reason="Remote control disabled during inference"
            )
            return
        if isinstance(self.runtime_settings_defaults, dict):
            await websocket.send(json.dumps({
                "type": "runtime_settings_state",
                "revision": self.runtime_settings_revision,
                **self.runtime_settings_defaults,
            }))
        try:
            async for message in self._policy_messages(websocket):
                receive_perf_ns = time.perf_counter_ns()
                if not remote_is_allowed():
                    await websocket.close(
                        code=1008, reason="Remote control disabled during inference"
                    )
                    return
                data = json.loads(message)
                parsed_perf_ns = time.perf_counter_ns()

                # The WebXR Disconnect button sends this marker before it
                # closes the transport. Release its owner without reporting
                # an unexpected controller loss; abnormal close/timeout still
                # use the existing fail-safe path in finally/get_fresh_observation.
                if isinstance(data, dict) and data.get("type") == "disconnect":
                    if self._release_controller_input(websocket, intentional=True):
                        # Authoritative ownership signal only: the UI derives
                        # its Connect button/status from this, not the raw
                        # transport. Best-effort; the socket may be closing.
                        try:
                            await websocket.send(json.dumps(
                                {"type": "controller_state", "owner": False}
                            ))
                        except Exception:
                            pass
                    return

                # Handle get_observation requests from TeLeRobot inference clients
                if isinstance(data, dict) and data.get("type") == "get_observation":
                    try:
                        obs_data = {}

                        # Robot state
                        if self.robot:
                            raw_obs = self.robot.get_observation()
                            for k, v in raw_obs.items():
                                if hasattr(v, "tolist"):
                                    obs_data[k] = v.tolist()
                                elif hasattr(v, "cpu"):
                                    obs_data[k] = v.cpu().tolist()
                                elif isinstance(v, (list, tuple, int, float)):
                                    obs_data[k] = v

                        # Camera frames from backend readers (Direct WSL or Bridge)
                        camera_frames = {}
                        for role, reader in self.camera_readers.items():
                            try:
                                frame = None
                                if hasattr(reader, "read_latest"):
                                    frame = reader.read_latest()
                                elif hasattr(reader, "latest_frame"):
                                    frame = reader.latest_frame

                                if frame is not None:
                                    import cv2

                                    _, jpeg = cv2.imencode(".jpg", frame)
                                    b64 = base64.b64encode(jpeg).decode("utf-8")
                                    frame_id = (
                                        reader.get_frame_id()
                                        if hasattr(reader, "get_frame_id")
                                        else 0
                                    )
                                    camera_frames[role] = {
                                        "encoding": "jpeg_base64",
                                        "data": b64,
                                        "shape": list(frame.shape),
                                        "frame_id": frame_id,
                                    }
                            except Exception:
                                pass

                        obs_data["cameras"] = camera_frames
                        await websocket.send(
                            json.dumps({"type": "observation", "data": obs_data})
                        )
                    except Exception as e:
                        await websocket.send(
                            json.dumps({"type": "error", "message": str(e)})
                        )
                    continue

                if isinstance(data, dict) and data.get("type") == "get_dataset_state":
                    await websocket.send(
                        json.dumps(
                            {"type": "dataset_state", **self.get_dataset_state()}
                        )
                    )
                    continue

                if isinstance(data, dict) and data.get("type") == "d3_probe":
                    try:
                        pong = self._handle_d3_probe(data, receive_perf_ns)
                    except Exception:
                        pong = None
                    if pong is not None:
                        try:
                            await websocket.send(json.dumps(pong, allow_nan=False))
                        except Exception:
                            pass
                    continue

                if isinstance(data, dict) and data.get("type") == "get_reset_preview":
                    await websocket.send(json.dumps(self._reset_preview()))
                    continue

                if (
                    isinstance(data, dict)
                    and data.get("type") == "get_dataset_pose_preview"
                ):
                    await websocket.send(json.dumps(self._dataset_pose_preview(data)))
                    continue

                if isinstance(data, dict) and data.get("type") == "start_policy":
                    await websocket.send(
                        json.dumps(self._start_policy_session(data, websocket))
                    )
                    continue

                if isinstance(data, dict) and data.get("type") == "policy_action":
                    await websocket.send(
                        json.dumps(self._execute_policy_action(data, websocket))
                    )
                    continue

                if isinstance(data, dict) and data.get("type") == "stop_policy":
                    await websocket.send(
                        json.dumps(self._stop_policy_session(data, websocket))
                    )
                    continue

                # Arbitrary motor execution remains disabled. Authorized reset,
                # dataset-pose, and policy protocols own motor access.
                # Never forward an arbitrary WebSocket payload to the robot.
                if isinstance(data, dict) and data.get("type") == "send_action":
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "error",
                                "code": "action_execution_disabled",
                                "message": (
                                    "Arbitrary WebSocket motor execution is disabled; "
                                    "use a backend-enforced narrow safety protocol"
                                ),
                            }
                        )
                    )
                    continue

                if isinstance(data, dict) and data.get("type") == "execute_reset":
                    await websocket.send(json.dumps(self._execute_reset_request(data)))
                    continue

                if (
                    isinstance(data, dict)
                    and data.get("type") == "execute_dataset_pose"
                ):
                    await websocket.send(
                        json.dumps(self._execute_dataset_pose_request(data))
                    )
                    continue

                # Diagnostic Capture relay from the Testing tab. Narrow
                # teleop_capture {enabled: bool} handled next to
                # runtime_settings: validates bool + owner/debug gating,
                # then atomically writes the EXISTING command file. Never
                # auto-starts; fail closed when debug/diagnostics is off.
                if isinstance(data, dict) and data.get("type") == "teleop_capture":
                    accepted = self._accept_teleop_capture(data, websocket)
                    await websocket.send(json.dumps({
                        "type": "teleop_capture_ack",
                        "accepted": bool(accepted),
                        "enabled": data.get("enabled") if accepted else None,
                    }))
                    continue

                # Runtime settings messages come from the VR/web UI.
                # They are handled separately from controller pose frames.
                if isinstance(data, dict) and data.get("type") == "runtime_settings":
                    accepted = self._accept_runtime_settings(data, websocket)
                    if not accepted:
                        with self._observation_lock:
                            authoritative_clamps = dict(self.runtime_settings_defaults or {})
                            revision = self.runtime_settings_revision
                        await websocket.send(json.dumps({
                            "type": "runtime_settings_ack",
                            "accepted": False,
                            "revision": revision,
                            "reason": "runtime_settings_rejected",
                            **authoritative_clamps,
                        }))
                    continue

                was_owner = self._observation_owner is websocket
                accepted = self._store_controller_observation(
                    data, websocket, receive_perf_ns=receive_perf_ns,
                    parsed_perf_ns=parsed_perf_ns,
                )
                if accepted and not was_owner and self._observation_owner is websocket:
                    # Ownership TRANSITION only: the grant signal that lets the
                    # UI show Connected even if the transport open was missed.
                    # Best-effort; ownership itself is already recorded above.
                    try:
                        await websocket.send(json.dumps(
                            {"type": "controller_state", "owner": True}
                        ))
                    except Exception:
                        pass
                if accepted:
                    for haptic_event in self._drain_haptic_events(websocket):
                        await websocket.send(
                            json.dumps({"type": "haptic_event", **haptic_event})
                        )
                if (
                    not accepted
                    and self._is_controller_observation(data)
                    and self._controller_rearm_notice_needed(websocket)
                ):
                    # A live WebXR page may remain connected while policy
                    # control starts/stops.  Tell it to send an explicit
                    # neutral packet using its current sequence number.
                    await websocket.send(
                        json.dumps({"type": "controller_rearm_required"})
                    )
        except Exception as e:
            if _websockets is not None and isinstance(
                e, _websockets.ConnectionClosedOK
            ):
                print("🔌 Connection closed normally.")
            elif _websockets is not None and isinstance(
                e, _websockets.ConnectionClosedError
            ):
                print(f"⚠️ Connection closed with error: {e}")
            else:
                print(f"❌ Unexpected error in handler: {e}")

        finally:
            with self._robot_action_lock:
                self._release_policy_session_locked(websocket)
            if self._release_controller_input(websocket):
                # The owner went away with the socket: revoke the UI signal.
                # Best-effort; a closing socket may refuse the send.
                try:
                    await websocket.send(json.dumps(
                        {"type": "controller_state", "owner": False}
                    ))
                except Exception:
                    pass
            with self._observation_lock:
                self._intentional_disconnects.discard(websocket)

    async def _policy_messages(self, websocket):
        """Yield messages while bounding silent policy-session ownership."""
        if not hasattr(websocket, "recv"):
            async for message in websocket:
                yield message
            return
        while True:
            timeout = None
            timed_out_session_id = None
            with self._robot_action_lock:
                active = self._active_policy_session
                if active is not None and active.get("owner") is websocket:
                    timeout = POLICY_SESSION_TIMEOUT_SECONDS - (
                        self._observation_clock() - active["last_activity"]
                    )
                    if timeout <= 0:
                        timed_out_session_id = self._expire_policy_session_locked(websocket)
            if timed_out_session_id is not None:
                try:
                    await websocket.send(
                        json.dumps(
                            self._policy_error(
                                "policy_session_timeout",
                                "Policy session timed out; start a fresh session",
                                timed_out_session_id,
                            )
                        )
                    )
                except Exception:
                    pass
                return
            try:
                message = await asyncio.wait_for(websocket.recv(), timeout=timeout)
            except asyncio.TimeoutError:
                with self._robot_action_lock:
                    session_id = self._expire_policy_session_locked(websocket)
                if session_id is not None:
                    try:
                        await websocket.send(
                            json.dumps(
                                self._policy_error(
                                    "policy_session_timeout",
                                    "Policy session timed out; start a fresh session",
                                    session_id,
                                )
                            )
                        )
                    except Exception:
                        pass
                return
            yield message

    async def start_websocket_server(self):
        if _websockets is None:
            raise RuntimeError(
                "The WebSocket server requires the optional 'websockets' package."
            )
        protocol = "wss" if self.ssl_context else "ws"
        print(f"🌐 WebSocket server listening on {protocol}://0.0.0.0:8080")
        self._server = await _websockets.serve(
            self.on_observation_received, "0.0.0.0", 8080, ssl=self.ssl_context
        )
        self._ready_event.set()
        await self._server.wait_closed()

    def _run_server_thread(self):
        loop = asyncio.new_event_loop()
        with self._lifecycle_lock:
            self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self.start_websocket_server())
        except BaseException as exc:
            with self._lifecycle_lock:
                self._startup_error = exc
        finally:
            self._ready_event.set()
            with self._lifecycle_lock:
                self.connected = False
                self._server = None
                self._loop = None
            loop.close()

    def connect(self):
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._ready_event.clear()
            self._startup_error = None
            # No start/ready echoes here: the single user-facing milestone
            # is the listen URL printed by the server thread once bound.
            self._thread = threading.Thread(target=self._run_server_thread, daemon=True)
            thread = self._thread
            thread.start()
        if not self._ready_event.wait(WEBSOCKET_STARTUP_TIMEOUT_SECONDS):
            with self._lifecycle_lock:
                loop = self._loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
            thread.join(1.0)
            raise TimeoutError("WebSocket server did not become ready")
        with self._lifecycle_lock:
            error = self._startup_error
            if error is not None:
                self._thread = None if not thread.is_alive() else thread
                raise RuntimeError("WebSocket server failed to start") from error
            self.connected = True
        # No second success echo here: the listen URL printed by the server
        # thread (once bound) is the single success milestone.

    async def disconnect(self, timeout: float = 5.0):
        self.clear_controller_input()
        with self._robot_action_lock:
            self._release_policy_session_locked()
        with self._lifecycle_lock:
            server, loop, thread = self._server, self._loop, self._thread
        if loop is not None and loop.is_running():
            print("🛑 Shutting down WebSocket server...")

            def _shutdown():
                if server is None:
                    loop.stop()
                else:
                    server.close()

            loop.call_soon_threadsafe(_shutdown)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._lifecycle_lock:
            self.connected = False
            if self._thread is not None and not self._thread.is_alive():
                self._thread = None


def setup_websocket_server(
    cert_file: str = None,
    key_file: str = None,
    robot=None,
    camera_readers=None,
    action_secret=None,
    action_lock=None,
    local_only=False,
    quest_capture_command_path=None,
) -> WebSocketServer:
    teleop_device = WebSocketServer(
        cert_file=cert_file,
        key_file=key_file,
        robot=robot,
        camera_readers=camera_readers,
        action_secret=action_secret,
        action_lock=action_lock,
        local_only=local_only,
        quest_capture_command_path=quest_capture_command_path,
    )
    teleop_device.connect()
    return teleop_device
