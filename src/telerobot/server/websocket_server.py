import asyncio
import base64
import hashlib
import hmac
import json
import math
import re
import ssl
import threading
import socket
import time
from pathlib import Path

import cv2
import websockets


JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)
GRIPPER_REQUEST_KEYS = {
    "type",
    "request_id",
    "issued_at",
    "gripper_target",
    "prepared_state",
    "signature",
}
GRIPPER_COMPLETION_KEYS = {"type", "request_id", "signature"}
SUPERVISED_STEP_REQUEST_KEYS = {
    "type",
    "request_id",
    "issued_at",
    "target_action",
    "prepared_state",
    "signature",
}
SUPERVISED_STEP_COMPLETION_KEYS = {"type", "request_id", "signature"}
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
MAX_PREPARED_STATE_CHANGE = 1.0
MAX_GRIPPER_DELTA = 10.0
MAX_SUPERVISED_ARM_DELTA = 1.0
MAX_SUPERVISED_GRIPPER_DELTA = 2.0
SUPERVISED_STEP_MIN_VERIFY_DELAY_SECONDS = 0.4
MAX_SUPERVISED_AFTER_ARM_MOVEMENT = 1.5
MAX_SUPERVISED_AFTER_GRIPPER_MOVEMENT = 2.5
REQUEST_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def create_gripper_signature(
    secret, request_id, issued_at, gripper_target, prepared_state
):
    """Bind one gripper request to its exact confirmed preparation values."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    payload = json.dumps(
        {
            "gripper_target": gripper_target,
            "issued_at": issued_at,
            "prepared_state": prepared_state,
            "request_id": request_id,
        },
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()


def create_supervised_step_signature(
    secret, request_id, issued_at, target_action, prepared_state
):
    """Bind one supervised request to its exact six targets and before-state."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    payload = json.dumps(
        {
            "issued_at": issued_at,
            "prepared_state": prepared_state,
            "request_id": request_id,
            "target_action": target_action,
        },
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()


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


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "0.0.0.0"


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
    ):
        self.connected = False
        self.last_observation = None
        self.last_runtime_settings = None
        self._dataset_state_lock = threading.Lock()
        self._dataset_state = {
            "configured": False,
            "recording": False,
            "finalized": False,
        }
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
        self._used_gripper_requests = {}
        self._used_supervised_step_requests = {}
        self._used_reset_requests = {}
        self._used_dataset_pose_requests = {}
        self._robot_action_lock = action_lock or threading.RLock()
        self._active_gripper_request = None
        self._active_supervised_step_request = None
        self._reset_callback = None
        self._reset_target_provider = None
        self._reset_active = False
        self._dataset_pose_callback = None
        self._dataset_pose_active = False
        self._active_policy_session = None
        self.local_only = self._configured_local_only
        self._clock = time.time
        self._server = None
        self._loop = None
        self._thread = None
        self._ready_event = threading.Event()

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

    def set_dataset_state(self, *, configured, recording, finalized):
        """Publish the backend's authoritative recording lifecycle state."""
        with self._dataset_state_lock:
            self._dataset_state = {
                "configured": bool(configured),
                "recording": bool(recording),
                "finalized": bool(finalized),
            }

    def get_dataset_state(self):
        with self._dataset_state_lock:
            return dict(self._dataset_state)

    def configure_reset(self, callback, target_provider):
        """Attach the existing controller reset without transferring robot ownership."""
        if not callable(callback) or not callable(target_provider):
            raise ValueError("Reset callback and target provider must be callable")
        self._reset_callback = callback
        self._reset_target_provider = target_provider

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

    @staticmethod
    def _gripper_error(code, message, request_id=None):
        response = {
            "type": "error",
            "code": code,
            "message": message,
            "motor_commands_sent": 0,
        }
        if request_id is not None:
            response["request_id"] = request_id
        return response

    def _expire_gripper_interlock_locked(self, now=None):
        active = self._active_gripper_request
        if active is not None and (
            self._clock() if now is None else now
        ) > active["expires_at"]:
            self._active_gripper_request = None

    def _expire_supervised_step_interlock_locked(self, now=None):
        active = self._active_supervised_step_request
        if active is not None and (
            self._clock() if now is None else now
        ) > active["expires_at"]:
            self._active_supervised_step_request = None

    def is_gripper_interlock_active(self):
        """Return whether VR/reset motor dispatch must remain paused."""
        with self._robot_action_lock:
            self._expire_gripper_interlock_locked()
            self._expire_supervised_step_interlock_locked()
            return (
                self._active_gripper_request is not None
                or self._active_supervised_step_request is not None
                or self._reset_active
                or self._dataset_pose_active
                or self._active_policy_session is not None
            )

    def is_policy_active(self):
        with self._robot_action_lock:
            return self._active_policy_session is not None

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
        self.last_observation = None
        return True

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
            self._expire_gripper_interlock_locked(now)
            self._expire_supervised_step_interlock_locked(now)
            if self.is_gripper_interlock_active():
                return self._policy_error(
                    "motor_interlock_active",
                    "Another motor operation is active",
                    session_id,
                )
            if self.robot is None:
                return self._policy_error(
                    "robot_not_connected", "Robot not connected", session_id
                )
            self._active_policy_session = {
                "session_id": session_id,
                "owner": websocket,
                "next_sequence": 0,
                "started_at": now,
            }
            self.local_only = True
            self.last_observation = None
        return {
            "type": "policy_started",
            "status": "ok",
            "session_id": session_id,
            "motor_commands_sent": 0,
        }

    def _execute_policy_action(self, data, websocket):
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
                return self._policy_error(
                    "policy_session_mismatch",
                    "No matching active policy session",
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
            if self.is_gripper_interlock_active():
                return self._supervised_step_error(
                    "motor_interlock_active", "Another motor operation is active"
                )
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
            self._expire_gripper_interlock_locked(now)
            self._expire_supervised_step_interlock_locked(now)
            if self.is_gripper_interlock_active():
                return self._supervised_step_error(
                    "motor_interlock_active", "Another motor operation is active", request_id
                )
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
            if self.is_gripper_interlock_active():
                return self._supervised_step_error(
                    "motor_interlock_active",
                    "Another motor operation is active",
                )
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
            self._expire_gripper_interlock_locked(now)
            self._expire_supervised_step_interlock_locked(now)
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
            if (
                self._active_gripper_request is not None
                or self._active_supervised_step_request is not None
                or self._reset_active
            ):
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
            self._reset_active = True
            try:
                self._reset_callback()
                after = self._fresh_robot_state(self.robot.get_observation())
                if after is None:
                    raise RuntimeError("after-state unavailable")
            except Exception as exc:
                self._reset_active = False
                return {
                    "type": "error",
                    "code": "reset_result_unknown",
                    "message": f"Reset result is unknown: {type(exc).__name__}",
                    "request_id": request_id,
                    "motor_commands_sent": "unknown_sequence",
                }
            self._reset_active = False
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

    def _complete_supervised_step_request(self, data):
        if not self._action_secret:
            return self._supervised_step_error(
                "supervised_step_protocol_disabled",
                "The supervised single-step protocol is not enabled",
            )
        if set(data) != SUPERVISED_STEP_COMPLETION_KEYS:
            return self._supervised_step_error(
                "invalid_supervised_step_completion",
                "The completion has missing or unexpected fields",
            )
        request_id = data.get("request_id")
        signature = data.get("signature")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            return self._supervised_step_error(
                "invalid_supervised_step_completion", "Invalid request ID"
            )
        if not isinstance(signature, str):
            return self._supervised_step_error(
                "invalid_supervised_step_completion",
                "Invalid completion signature",
                request_id,
            )

        with self._robot_action_lock:
            self._expire_supervised_step_interlock_locked()
            active = self._active_supervised_step_request
            if (
                active is None
                or active["request_id"] != request_id
                or not hmac.compare_digest(active["signature"], signature)
            ):
                return self._supervised_step_error(
                    "supervised_step_interlock_mismatch",
                    "No matching active supervised-step interlock",
                    request_id,
                )
            if self._clock() - active["sent_at"] < SUPERVISED_STEP_MIN_VERIFY_DELAY_SECONDS:
                return self._supervised_step_error(
                    "supervised_step_verification_too_early",
                    "After-state verification was requested too early",
                    request_id,
                )
            try:
                after_state = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                after_state = None
            if after_state is None:
                return self._supervised_step_error(
                    "after_state_unavailable",
                    "A complete fresh after-state could not be read",
                    request_id,
                )
            for index, value in enumerate(after_state):
                limit = (
                    MAX_SUPERVISED_AFTER_ARM_MOVEMENT
                    if index < 5
                    else MAX_SUPERVISED_AFTER_GRIPPER_MOVEMENT
                )
                if abs(value - active["prepared_state"][index]) > limit + 1e-6:
                    return self._supervised_step_error(
                        "after_state_movement_exceeded",
                        f"After-state movement for {JOINT_ORDER[index]} exceeded the limit",
                        request_id,
                    )
            self._active_supervised_step_request = None
            return {
                "type": "supervised_step_completed",
                "status": "ok",
                "request_id": request_id,
                "after_state": after_state,
                "motor_commands_sent": 1,
            }

    def _execute_supervised_step_request(self, data):
        if not self._action_secret:
            return self._supervised_step_error(
                "supervised_step_protocol_disabled",
                "The supervised single-step protocol is not enabled",
            )
        if set(data) != SUPERVISED_STEP_REQUEST_KEYS:
            return self._supervised_step_error(
                "invalid_supervised_step_request",
                "The request has missing or unexpected fields",
            )
        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            return self._supervised_step_error(
                "invalid_supervised_step_request", "Invalid request ID"
            )
        issued_at = data.get("issued_at")
        if (
            isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or not math.isfinite(float(issued_at))
        ):
            return self._supervised_step_error(
                "invalid_supervised_step_request",
                "Request timestamp must be finite",
                request_id,
            )
        issued_at = float(issued_at)
        prepared_state = self._finite_state(data.get("prepared_state"))
        target_action = self._finite_target_action(data.get("target_action"))
        if prepared_state is None or target_action is None:
            return self._supervised_step_error(
                "invalid_supervised_step_request",
                "Request must contain six finite .pos targets and before-state values",
                request_id,
            )
        try:
            expected_signature = create_supervised_step_signature(
                self._action_secret,
                request_id,
                issued_at,
                target_action,
                prepared_state,
            )
        except (TypeError, ValueError):
            return self._supervised_step_error(
                "invalid_supervised_step_request",
                "Request could not be signed",
                request_id,
            )
        signature = data.get("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(
            signature, expected_signature
        ):
            return self._supervised_step_error(
                "supervised_step_authorization_failed",
                "Supervised-step authorization failed",
                request_id,
            )

        now = self._clock()
        age = now - issued_at
        if (
            age < -GRIPPER_REQUEST_FUTURE_TOLERANCE_SECONDS
            or age > GRIPPER_REQUEST_TTL_SECONDS
        ):
            return self._supervised_step_error(
                "supervised_step_request_expired",
                "The confirmed supervised step has expired",
                request_id,
            )

        with self._robot_action_lock:
            self._expire_gripper_interlock_locked(now)
            self._expire_supervised_step_interlock_locked(now)
            oldest_allowed = now - GRIPPER_REQUEST_TTL_SECONDS
            self._used_supervised_step_requests = {
                key: timestamp
                for key, timestamp in self._used_supervised_step_requests.items()
                if timestamp >= oldest_allowed
            }
            if request_id in self._used_supervised_step_requests:
                return self._supervised_step_error(
                    "supervised_step_request_replayed",
                    "This supervised step has already been consumed",
                    request_id,
                )
            if (
                self._active_gripper_request is not None
                or self._active_supervised_step_request is not None
            ):
                return self._supervised_step_error(
                    "motor_interlock_active",
                    "Another one-shot command awaits after-state verification",
                    request_id,
                )
            if self.robot is None:
                return self._supervised_step_error(
                    "robot_not_connected", "Robot not connected", request_id
                )
            try:
                fresh_state = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                fresh_state = None
            if fresh_state is None:
                return self._supervised_step_error(
                    "fresh_state_unavailable",
                    "A complete fresh robot state could not be read",
                    request_id,
                )
            if max(
                abs(fresh - prepared)
                for fresh, prepared in zip(fresh_state, prepared_state)
            ) > MAX_PREPARED_STATE_CHANGE:
                return self._supervised_step_error(
                    "prepared_state_stale",
                    "Robot state changed after confirmation; prepare again",
                    request_id,
                )
            for index, key in enumerate(JOINT_ORDER):
                limit = (
                    MAX_SUPERVISED_ARM_DELTA
                    if index < 5
                    else MAX_SUPERVISED_GRIPPER_DELTA
                )
                target = target_action[key]
                if (
                    abs(target - prepared_state[index]) > limit + 1e-6
                    or abs(target - fresh_state[index]) > limit + 1e-6
                ):
                    return self._supervised_step_error(
                        "supervised_step_delta_exceeded",
                        f"Target for {key} exceeds the backend single-step cap",
                        request_id,
                    )

            self._used_supervised_step_requests[request_id] = now
            self._active_supervised_step_request = {
                "request_id": request_id,
                "signature": signature,
                "sent_at": now,
                "expires_at": now + GRIPPER_REQUEST_TTL_SECONDS,
                "prepared_state": prepared_state,
            }
            try:
                self.robot.send_action(target_action)
            except Exception:
                return {
                    "type": "error",
                    "code": "supervised_step_result_unknown",
                    "message": "The motor result is unknown; do not retry this request",
                    "request_id": request_id,
                    "motor_commands_sent": "unknown",
                }
        return {
            "type": "supervised_step_sent",
            "status": "ok",
            "request_id": request_id,
            "motor_commands_sent": 1,
        }

    def _complete_gripper_request(self, data):
        if not self._action_secret:
            return self._gripper_error(
                "gripper_protocol_disabled",
                "The one-shot gripper protocol is not enabled",
            )
        if set(data) != GRIPPER_COMPLETION_KEYS:
            return self._gripper_error(
                "invalid_gripper_completion",
                "The gripper completion has missing or unexpected fields",
            )

        request_id = data.get("request_id")
        signature = data.get("signature")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            return self._gripper_error(
                "invalid_gripper_completion", "Invalid request ID"
            )
        if not isinstance(signature, str):
            return self._gripper_error(
                "invalid_gripper_completion",
                "Invalid completion signature",
                request_id,
            )

        with self._robot_action_lock:
            self._expire_gripper_interlock_locked()
            active = self._active_gripper_request
            if (
                active is None
                or active["request_id"] != request_id
                or not hmac.compare_digest(active["signature"], signature)
            ):
                return self._gripper_error(
                    "gripper_interlock_mismatch",
                    "No matching active gripper interlock",
                    request_id,
                )

            try:
                after_state = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                after_state = None
            if after_state is None:
                return self._gripper_error(
                    "after_state_unavailable",
                    "A complete fresh after-state could not be read",
                    request_id,
                )

            self._active_gripper_request = None
            return {
                "type": "gripper_action_completed",
                "status": "ok",
                "request_id": request_id,
                "after_state": after_state,
                "motor_commands_sent": 1,
            }

    def _execute_gripper_request(self, data):
        if not self._action_secret:
            return self._gripper_error(
                "gripper_protocol_disabled",
                "The one-shot gripper protocol is not enabled",
            )
        if set(data) != GRIPPER_REQUEST_KEYS:
            return self._gripper_error(
                "invalid_gripper_request",
                "The gripper request has missing or unexpected fields",
            )

        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            return self._gripper_error(
                "invalid_gripper_request", "Invalid request ID"
            )

        issued_at = data.get("issued_at")
        gripper_target = data.get("gripper_target")
        if (
            isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or not math.isfinite(float(issued_at))
            or isinstance(gripper_target, bool)
            or not isinstance(gripper_target, (int, float))
            or not math.isfinite(float(gripper_target))
        ):
            return self._gripper_error(
                "invalid_gripper_request",
                "Request timestamp and gripper target must be finite numbers",
                request_id,
            )
        issued_at = float(issued_at)
        gripper_target = float(gripper_target)

        prepared_state = self._finite_state(data.get("prepared_state"))
        if prepared_state is None:
            return self._gripper_error(
                "invalid_gripper_request",
                "Prepared state must contain exactly six finite values",
                request_id,
            )

        try:
            expected_signature = create_gripper_signature(
                self._action_secret,
                request_id,
                issued_at,
                gripper_target,
                prepared_state,
            )
        except (TypeError, ValueError):
            return self._gripper_error(
                "invalid_gripper_request", "Request could not be signed", request_id
            )
        signature = data.get("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(
            signature, expected_signature
        ):
            return self._gripper_error(
                "gripper_authorization_failed",
                "Gripper request authorization failed",
                request_id,
            )

        now = self._clock()
        age = now - issued_at
        if (
            age < -GRIPPER_REQUEST_FUTURE_TOLERANCE_SECONDS
            or age > GRIPPER_REQUEST_TTL_SECONDS
        ):
            return self._gripper_error(
                "gripper_request_expired",
                "The confirmed gripper request has expired",
                request_id,
            )

        with self._robot_action_lock:
            self._expire_gripper_interlock_locked(now)
            self._expire_supervised_step_interlock_locked(now)
            oldest_allowed = now - GRIPPER_REQUEST_TTL_SECONDS
            self._used_gripper_requests = {
                key: timestamp
                for key, timestamp in self._used_gripper_requests.items()
                if timestamp >= oldest_allowed
            }
            if request_id in self._used_gripper_requests:
                return self._gripper_error(
                    "gripper_request_replayed",
                    "This gripper request has already been consumed",
                    request_id,
                )
            if (
                self._active_gripper_request is not None
                or self._active_supervised_step_request is not None
            ):
                return self._gripper_error(
                    "gripper_interlock_active",
                    "Another one-shot command is awaiting after-state verification",
                    request_id,
                )
            if self.robot is None:
                return self._gripper_error(
                    "robot_not_connected", "Robot not connected", request_id
                )

            try:
                fresh_state = self._fresh_robot_state(self.robot.get_observation())
            except Exception:
                fresh_state = None
            if fresh_state is None:
                return self._gripper_error(
                    "fresh_state_unavailable",
                    "A complete fresh robot state could not be read",
                    request_id,
                )

            max_state_change = max(
                abs(fresh - prepared)
                for fresh, prepared in zip(fresh_state, prepared_state)
            )
            if max_state_change > MAX_PREPARED_STATE_CHANGE:
                return self._gripper_error(
                    "prepared_state_stale",
                    "Robot state changed after confirmation; prepare again",
                    request_id,
                )
            if abs(gripper_target - fresh_state[5]) > MAX_GRIPPER_DELTA:
                return self._gripper_error(
                    "gripper_delta_exceeded",
                    "Gripper target exceeds the backend safety delta",
                    request_id,
                )

            action = {
                key: gripper_target if index == 5 else fresh_state[index]
                for index, key in enumerate(JOINT_ORDER)
            }
            # Consume before the motor write. If acknowledgement is lost or the
            # write raises, replay remains forbidden because the result is unknown.
            self._used_gripper_requests[request_id] = now
            self._active_gripper_request = {
                "request_id": request_id,
                "signature": signature,
                "expires_at": now + GRIPPER_REQUEST_TTL_SECONDS,
            }
            try:
                self.robot.send_action(action)
            except Exception:
                return {
                    "type": "error",
                    "code": "gripper_result_unknown",
                    "message": "The motor result is unknown; do not retry this request",
                    "request_id": request_id,
                    "motor_commands_sent": "unknown",
                }

        return {
            "type": "gripper_action_sent",
            "status": "ok",
            "request_id": request_id,
            "motor_commands_sent": 1,
        }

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
        try:
            async for message in websocket:
                if not remote_is_allowed():
                    await websocket.close(
                        code=1008, reason="Remote control disabled during inference"
                    )
                    return
                data = json.loads(message)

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

                # Arbitrary motor execution remains disabled. The narrow command
                # protocols below own their authentication and safety interlocks.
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

                if (
                    isinstance(data, dict)
                    and data.get("type") == "send_gripper_action"
                ):
                    await websocket.send(
                        json.dumps(self._execute_gripper_request(data))
                    )
                    continue

                if (
                    isinstance(data, dict)
                    and data.get("type") == "complete_gripper_action"
                ):
                    await websocket.send(
                        json.dumps(self._complete_gripper_request(data))
                    )
                    continue

                if (
                    isinstance(data, dict)
                    and data.get("type") == "send_supervised_step"
                ):
                    await websocket.send(
                        json.dumps(self._execute_supervised_step_request(data))
                    )
                    continue

                if (
                    isinstance(data, dict)
                    and data.get("type") == "complete_supervised_step"
                ):
                    await websocket.send(
                        json.dumps(self._complete_supervised_step_request(data))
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

                # Runtime settings messages come from the VR/web UI.
                # They are handled separately from controller pose frames.
                if isinstance(data, dict) and data.get("type") == "runtime_settings":
                    workspace_scale = data.get("workspace_scale")
                    gripper_trigger_mode = data.get("gripper_trigger_mode")
                    motion_smoothing = data.get("motion_smoothing", "Off")
                    gripper_speed_mode = data.get("gripper_speed_mode")

                    valid_smoothing_presets = (
                        "Off",
                        "Light",
                        "Balanced",
                        "Smooth",
                        "Very Smooth",
                    )
                    if gripper_speed_mode is not None:
                        valid_gripper_speed_modes = ("Normal", "Slow")
                        if gripper_speed_mode not in valid_gripper_speed_modes:
                            gripper_speed_mode = "Normal"

                    if (
                        workspace_scale in ("1:1 (Normal)", "2:1 (Delicate)")
                        and gripper_trigger_mode
                        in (
                            "Press Trigger to Close",
                            "Press Trigger to Open",
                        )
                        and motion_smoothing in valid_smoothing_presets
                    ):
                        runtime_dict = {
                            "workspace_scale": workspace_scale,
                            "gripper_trigger_mode": gripper_trigger_mode,
                            "motion_smoothing": motion_smoothing,
                        }
                        if gripper_speed_mode is not None:
                            runtime_dict["gripper_speed_mode"] = gripper_speed_mode
                        self.last_runtime_settings = runtime_dict
                    else:
                        print(f"⚠️ Ignored invalid runtime settings message: {data}")

                    continue

                self.last_observation = data
        except websockets.ConnectionClosedOK:
            print("🔌 Connection closed normally.")
        except websockets.ConnectionClosedError as e:
            print(f"⚠️ Connection closed with error: {e}")
        except Exception as e:
            print(f"❌ Unexpected error in handler: {e}")

        finally:
            with self._robot_action_lock:
                self._release_policy_session_locked(websocket)

    async def start_websocket_server(self):
        protocol = "wss" if self.ssl_context else "ws"
        print(f"🌐 WebSocket server listening on {protocol}://0.0.0.0:8080")
        self._server = await websockets.serve(
            self.on_observation_received, "0.0.0.0", 8080, ssl=self.ssl_context
        )
        self._ready_event.set()
        await self._server.wait_closed()

    def _run_server_thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self.start_websocket_server())
        finally:
            self._loop.close()

    def connect(self):
        print("🚀 Starting websocket server thread...")
        self._thread = threading.Thread(target=self._run_server_thread, daemon=True)
        self._thread.start()
        self._ready_event.wait()
        self.connected = True
        protocol = "wss" if self.ssl_context else "ws"
        print(f"✅ WebSocket server is ready and running in background ({protocol}://)")

    async def disconnect(self):
        if self._server and self._loop and self._loop.is_running():
            print("🛑 Shutting down WebSocket server...")

            def _shutdown():
                self._server.close()

            self._loop.call_soon_threadsafe(_shutdown)
        self.connected = False


def setup_websocket_server(
    cert_file: str = None,
    key_file: str = None,
    robot=None,
    camera_readers=None,
    action_secret=None,
    action_lock=None,
    local_only=False,
) -> WebSocketServer:
    teleop_device = WebSocketServer(
        cert_file=cert_file,
        key_file=key_file,
        robot=robot,
        camera_readers=camera_readers,
        action_secret=action_secret,
        action_lock=action_lock,
        local_only=local_only,
    )
    teleop_device.connect()
    return teleop_device
