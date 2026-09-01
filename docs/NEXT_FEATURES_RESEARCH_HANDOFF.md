# TeLeRobot — Next-Features Research Handoff

- **Date:** 2026-09-02
- **Baseline commit:** `24ab93c` ("Polish dataset fusion and validation details", branch `codex/post-0.6-development`, clean worktree)
- **Purpose:** a single, evidence-labelled research handoff so a future Codex/OpenCode implementation worker can plan (a) SO-101 model deployment, (b) Quest teleop/IK hardening, (c) correction-takeover / HIL, and (d) phone teleoperation without re-doing the investigation.
- **Status:** research documentation **only**. This document changes no behavior, no code, no configuration, and no dependencies. **No tests were run** during its production. No upstream feature should be treated as supported without re-checking the cited primary source.

**Evidence labels (preserved throughout):**

| Label | Meaning |
|---|---|
| `[VF-up]` | Verified upstream fact — the cited source was opened on 2026-09-02 |
| `[VF-code]` | Verified in this repo by file reading (references re-verified against `24ab93c`) |
| `[RI]` | Repository inference (reasonable reading, not directly stated) |
| `[AR]` | Architectural recommendation (a proposal, not a fact) |
| `[UV]` | Unknown / unverified |

## How to use this document

Treat every `[VF-code]` reference as accurate for commit `24ab93c` and every `[VF-up]` claim as accurate for the linked source as opened on 2026-09-02 — but re-open the link before building on it, because upstream `main` moves fast (it was already 0.6.2-dev, 42 commits past v0.6.1 at research time [VF-up]). Implement work in the phase order of §7; §3 items H1–H9 are deliberately independent, small, and revertable. §2 is the deployability ground truth for optional models; §4 and §5 are target designs, not current behavior. Anything labelled `[AR]` is a recommendation open to review; anything `[UV]` must be resolved by hardware validation (Appendix A) or by re-checking a primary source, never by assumption.

---

## 1. Current architecture relevant to future work

### 1.1 Policy / model registry [VF-code]

- `launcher/training_configuration.py` defines `POLICY_REGISTRY: tuple[PolicySpec, ...]` (:113–170) of frozen-dataclass `PolicySpec` (:43–110). The module docstring reads: *"Central policy catalog and safe LeRobot training argument construction. The dashboard, training controller, checkpoint inspection, and platform preflight all consume this catalog."* — i.e. this is the single source of truth for policy facts (corrected quotation; the phrase "single source of truth" does not literally appear).
- `README.md` (:368–369) instructs: *"Add or change training policies only through the central catalog and argument builder in `launcher/training_configuration.py`."* [VF-code]
- `PolicySpec` fields (:44–66):
  - `source`: `"type"` → emitted as `--policy.type=<type>`, `"path"` → emitted as `--policy.path=<pretrained_id>` (`build_lerobot_training_arguments` :303, branches :326/:328).
  - `type`, `pretrained_id`, `default_batch_size`, `reference_steps`, `reference_preset`/`default_preset`, `dependency_group`, `dependencies`, `device`, `dtype`, `warning`, `requires_task`, `training_overrides` (validated against `_TRAINING_OVERRIDE_TYPES` :19–26).
  - Rollout fields (internal execution contract, deliberately omitted from `as_dict()`): `execution_mode` (`"single"|"chunk"`, validated :79), `execution_queue_capacity` (default 2), `execution_preload_target` (default 1), `execution_max_observation_age` (default 0.25 s) — note the actual names carry the `execution_` prefix.
  - `rollout_supported: bool` and `inference_smoothing_supported: bool = False`.
  - `optional_environment: OptionalPolicyTarget | None` (:66) — the DLC link (§1.2).
- Current entries (verified values):
  - **ACT** — `type=act`, `source=type`, `rollout_supported=True`, `inference_smoothing_supported=True` (:114–121).
  - **Diffusion** — `type=diffusion`, `source=type`, `rollout_supported=True`, smoothing supported (:122–129).
  - **SmolVLA** — `source=path`, `pretrained_id=lerobot/smolvla_base`, `device=cuda`, `requires_task=True`, `rollout_supported=False`, `execution_mode="chunk"`, queue 64 / preload 2, `optional_environment=OptionalPolicyTarget(family="smolvla", …)` (:130–147).
  - **Pi0** — `source=path`, `pretrained_id=lerobot/pi0_base`, `device=cuda`, `dtype=bfloat16`, `rollout_supported=False`, chunk queue 64 / preload 2, `training_overrides` incl. `compile_model=True`, `gradient_checkpointing=True`, `optional_environment=OptionalPolicyTarget(family="pi", lerobot_extra="pi", …)` (:148–169).
- Training launches upstream `lerobot-train`: `launcher/training_checkpoint_controller.py` `_build_command` (:505) runs `…/bin/lerobot-train` (:517) with args from `build_lerobot_training_arguments` (`training_configuration.py` :303). Resume uses `--config_path=<path> --resume=true` (`training_configuration.py` :323), with `scripts/prepare_training_resume.py` producing a *"LeRobot 0.6-compatible copy"* (:35) that migrates legacy pre-0.6/0.5-era config fields (e.g. `eval_freq`→`env_eval_freq`, RA-BC field removal, :18–44).

### 1.2 Optional / DLC policy environments [VF-code]

- `launcher/optional_policy_lifecycle.py` — class `OptionalPolicyEnvironmentService` (:717) with docstring *"One guarded, asynchronous DLC lifecycle for all optional families."* (:718).
- Per-family transactional venvs under `~/.local/share/telerobot/optional-policies/environments/<family>` (Windows root at `launcher/headless_windows_main.py` :327; `environments` sub-dir in `optional_policy_lifecycle.py` :202/:415; native-Linux equivalent `launcher/linux_main.py` :275–282).
- Reviewed install script `_command_script` (:604–651): `python -m venv` → `pip --no-deps setuptools==80.10.2 wheel==0.47.0` (:623–625) → `pip --no-deps -r install/requirements-wsl-lock.txt` (:626) → `pip --no-deps 'lerobot[<extra>]==0.6.0'` (:627) → `pip --no-deps -e <project>` (:628) → health import check (:629).
- Health check `_IMPORT_CHECK` (`launcher/optional_policy_lifecycle.py` :29–37): `assert version('lerobot') == '0.6.0'` plus importing the family `health_modules` (e.g. `lerobot.policies.smolvla.modeling_smolvla`, `lerobot.policies.pi0.modeling_pi0` — `training_configuration.py` :142–145, :165–167).
- Best-effort weight pre-download: `huggingface_hub.snapshot_download(pretrained_id)` into the shared HF cache; failure must NOT fail the dependency install (:631–650).
- Atomic publish / commit / rollback: `publish` / `commit_publish` / `rollback_publish` in both operations classes (protocol :119–121; Linux `LocalEnvironmentOperations` :153/:264–301; Windows-over-WSL `WslEnvironmentOperations` :379/:484–520).
- `OptionalPolicyTarget.__post_init__` (:50–58) **refuses** any lock other than `install/requirements-wsl-lock.txt` (:55–56) and any lerobot version other than `LEROBOT_VERSION = "0.6.0"` (:25, :57–58): *"Optional policy environments require LeRobot 0.6.0"*.
- The resolved environment's python/bin path routes into the `lerobot-train` command (`training_checkpoint_controller.py` :517 uses `environment_path or self._venv_path`), and rollout helpers likewise resolve through it.

### 1.3 Policy rollout path [VF-code]

- **`PolicyPoseController`** (`launcher/policy_pose_controller.py` :78). `_policy_start_interlock` (:262–299) requires, in order: policy idle/pose not preparing (:263), pose-notice acknowledgement `pose_notice_required` (:265–266), backend ready + valid context (:267), `action_authorized` — i.e. the backend `action_secret` is live (:269), no robot operation busy (:271), environment available (:273), checkpoint valid (:275), dataset valid (:277), supported policy (:280–283), smoothing config restricted to `off|light|balanced` and gated by `inference_smoothing_supported` (:284–290), task present for VLA (`vla_task_required` :291–292), `rollout_supported` gate (`policy_rollout_unavailable` :293–296 — comment: *"chunk timing and buffered action delivery are not yet hardware-validated at 30 Hz"*), and offline compatibility (:297–298).
- Dataset-derived start-pose move comes first: `request_policy_start` (:133–145) routes through `_begin_pose_locked(readiness, "policy")` unless the pose is already verified for the exact context; `complete_dataset_pose` (:156–186) then re-runs the interlock before starting the policy.
- Offline compatibility check: `launcher/policy_runtime.py` `evaluate_offline_compatibility` (:201) — action-dim equality (:219–236) and camera-set match with the `{"right_wrist": "wrist"}` map (:242–245).
- **`PolicyPoseTransport`** (`launcher/policy_pose_transport.py`): launches `scripts/run_policy_rollout.py` under `wsl.exe` (command prefix :144, path :231) and writes the one-shot `action_secret` to the helper's **stdin only** (:247). Cancel terminates the helper process tree: `_cancel_current` (:449) → `_terminate` (:506–518, `taskkill_argv` fallback :518). Session binding is verified against `backend_process.action_secret` and `session_id != readiness.backend_session_id` (:489–493).
- **Helper** `scripts/run_policy_rollout.py`: generic load via `get_policy_class(policy_type).from_pretrained` + saved pre/post processors `make_pre_post_processors` (:100–111); re-checks `requires_task` (:90–91) and **hard-refuses** non-`rollout_supported` specs: *"30 Hz VLA chunk inference is intentionally gated until verified"* (:92–98, raise at :94–98). Queue params flow from the spec (`execution_mode`/`queue_capacity`/`preload_target`/`max_observation_age` keyword mapping :136–139).
- **`PolicyActionEngine`** (`launcher/policy_inference.py` :116): single mode `select_action` (ACT/Diffusion; capacity 2, preload 1, max obs age 0.25 s defaults) vs chunk mode `predict_action_chunk` (queue 64 for VLAs — delivery **disabled until verified**, see the gate above). `MonotonicDeadlineSchedule` (:75) drives cadence at `--fps` default 30.0 (`run_policy_rollout.py` :409, schedule :327). Queue underrun → fail-closed stop: *"No fresh action was ready at the cadence deadline; policy stopped"* (:335–343); stale observations are refused by the engine's max-age check (module docstring: no RTC, no interpolation, no stale-action reuse, `policy_inference.py` :1–6). Optional EMA action smoothing `off/light/balanced` = alpha 1.0/0.75/0.5 (:153–154), gated to ACT/Diffusion via `inference_smoothing_supported`.
- **6-joint action vectors are HARD-CODED**: `JOINT_ORDER` (shoulder_pan/shoulder_lift/elbow_flex/wrist_flex/wrist_roll/gripper `.pos`) in `launcher/policy_inference.py` :20–27 and duplicated in `scripts/run_policy_rollout.py` :26–33. Non-6-DOF policies cannot roll out without code changes. [VF-code]
- **Transport security:** HMAC-signed `start_policy` / `policy_action` / `stop_policy` messages carrying session id + monotonic sequence + TTL, over the WS to `127.0.0.1:8080` (`src/telerobot/server/websocket_server.py` :420–624; key set `POLICY_ACTION_KEYS` :38; sequence consumption and exactly-one `robot.send_action` per signed frame under `_robot_action_lock` :502, :560–565; signature failure / unknown result releases the session :546–552, :566–571).
- **No dataset recording exists during rollout** — verified absence: `run_policy_rollout.py` contains no `LeRobotDataset`/`add_frame` code (only `get_dataset_state` queries) — and recording is mutually exclusive with policy (§1.7). [VF-code]

### 1.4 FramePacket / controller-ownership contract (THE input-adapter contract; currently implicit and undocumented [VF-code])

- WS endpoint `0.0.0.0:8080` (wss when certs present) — `websocket_server.py` :1237–1239.
- JSON frame shape: `{action: none|reset|start_episode|stop_episode|discard_episode|save_dataset, left:{pos[3], rot[4], joystickX, enabled, trigger, buttonA, buttonB}, right:{…}}`. A *controller packet* is a dict **without** a `type` key with valid side(s): `_controller_packets` (`src/telerobot/server/websocket_server.py` :266–280); per-packet validation in `Controller._valid_controller_observation` (`src/telerobot/controller/controller.py` :160–186, incl. finite `joystickX`/`trigger` :180).
- **Ownership:** the first socket sending a valid (or neutral, when re-arm is pending) frame becomes `_observation_owner`; non-owner frames are silently dropped; protocol messages never claim ownership (:327–353, :341–349).
- **Freshness:** `CONTROLLER_INPUT_TIMEOUT_SECONDS = 0.3` on the server monotonic clock (:44, expiry path :355–367) → clear input + `require_rearm` + a single loss transition consumed by `cli.py` `_fetch_controller_input` (:52–63; cli.py :712–716).
- **Rearm:** control resumes only after a frame with `enabled == False` **and** `|joystickX| < CONTROLLER_INPUT_NEUTRAL_DEADZONE` — `CONTROLLER_INPUT_NEUTRAL_DEADZONE = 0.15` (:50, `_is_neutral_controller_observation` :287–300). *(Note: trigger state is NOT part of neutrality — see H4.)*
- **Intentional disconnect marker** `{type:"disconnect"}` → release ownership without a loss event, plus close-time blacklist `_intentional_disconnects` (:332–333, :369–375, :1172–1177).
- **Remote lockdown during inference:** `local_only` forced `True` when a policy session starts (:480); remote peers are closed with code 1008 `"Remote control disabled during inference"` (:970–981).
- **Gap:** runtime-settings messages require **no ownership and no signature** — any connected browser may change scale/smoothing/gripper settings (:1119–1157). [VF-code]
- Arbitrary motor commands are rejected: `{type:"send_action"}` → error `action_execution_disabled` (:1086–1102).
- Reference non-browser client: `scripts/backend_client.py` — localhost-only (`wss?://127.0.0.1:8080`, :1–28). [VF-code]

### 1.5 Quest teleop / IK pipeline [VF-code unless labelled]

**Browser** (`src/telerobot/web_ui/`): A-Frame **1.5.0** (`index.html` :9) + super-hands 3.0.5 (:13) with `left-hand`/`right-hand` entities (:54, :66). `js/components/controller-axes.js`: tick throttled at **16 ms ≈ 60 Hz/hand** (:84 — inline comment says "~60fps for smooth rotation"; the **backend** comment at `src/telerobot/server/websocket_server.py` :42 instead claims *"Quest sends controller frames at roughly 30 Hz"* — a documentation mismatch, see H8 [RI]). Per-hand `pos` = grab-relative delta while grabbing else zero (`controller-axes.js` :377–388 vs :400–405, sent :432–450), `rot` = absolute quaternion `[x,y,z,w]` (:436–439); neutral fallback `pos:[0,0,0] rot:[0,0,0,1] enabled:false` (`websocket-manager.js` :226–229, :274–277). Quest button indices comment: `0 = trigger, 1 = grip, 3 = thumbstick, 4 = A/X, 5 = B/Y` (`controller-axes.js` :191). Redundant browser-side grab-yaw-latched position deltas are also computed (`onGripDown` :245–263, inverse-yaw rotation :386–388) → **double latching** (browser yaw + backend latch); net effect is still incremental [RI].

**Backend mapping** — `src/telerobot/controller/vr_processor.py`:
- `MapVRActionToRobotAction.action` (:139): `mapped_pos = (-z, -x, y)` (:161–165); rotvec via `lerobot`'s `Rotation.from_quat` → `as_rotvec` with negated-permute `(−ry, −rx, −rz)` (:167–174).
- Incremental clutch: rising edge of `enabled` (or nonzero joystick) latches `_pos_reference`/`_rotvec_reference` and resets smoother/roll offset (:183–194); targets `= (current − ref) × position_scale | rotation_scale` (:196–202); release zeroes deltas and clears latch (:215–227) — the external `EEReferenceAndDelta` holds the last command while disabled (§3).
- No dedicated recenter button: implicit re-latch on every grip press. A scale change mid-grip clears the latch (`update_runtime_settings` (def :83) → `scale_changed → reset_input_state()`, :101–135, esp. :134–135; callers: `controller.py` :129, `cli.py` :626/:685).
- Wrist roll: `joystickX` integrated at `wrist_roll_rate = 0.7 rad/s` (:67), deadzone 0.15 (:80), `dt ≤ 0.1 s` (:209), works **ungripped** (:180–181, :212–213).
- Gripper: trigger → velocity `(trigger*2 − 1)` or inverted `1 − trigger*2` by mode (:246–249) × `gripper_speed_scale` (:251; 1.0 Normal / **0.25 Slow**, `src/telerobot/cli.py` :624, :681) → upstream `GripperVelocityToJoint(speed_factor=20.0)` (chain :328–330; `config.yaml` `gripper_speed_factor: 20.0`).
- Processor chain (`build_vr_to_arm_processor`, :294–339): `MapVRActionToRobotAction` (local) → `EEReferenceAndDelta(use_latched_reference=True)` (:318–323) → `EEBoundsAndSafety(end_effector_bounds, max_ee_step_m)` (:324–327, **no `raise_on_jump` argument passed** — see §3 intro) → `GripperVelocityToJoint` → `InverseKinematicsEEToJoints(initial_guess_current_joints=True)` (:331–335). Import shim handles the upstream `so_follower`/`so100_follower` rename (:19–31).

**IK:** `SORobotKinematics(RobotKinematics)` in `src/telerobot/controller/kinematics.py` (:15) — built on `lerobot.model.kinematics.RobotKinematics` (placo-based; `placo==0.9.15` in `install/requirements-wsl-lock.txt` :114), URDF `simulation/SO101/so101_new_calib.urdf`, `target_frame_name="gripper_frame_link"` (:28–29). **TeLeRobot ADDS** `solver.add_regularization_task(regularization)` (:39; config value 1.0e-3, `config.yaml` :22) which upstream does not. The registry `_KINEMATICS_REGISTRY` maps **both** `"so100"` and `"so101"` → the same class (:42–45). `config.yaml` sets `type: so100` under `arms.right` (:18) — intentionally aliased [RI].

**Smoothing:** `src/telerobot/controller/smoothing/` — One€ (`one_euro.py`) over 6 EE channels (`motion_smoother.py` `TARGET_COUNT = 6`, :12). Presets (`presets.py` :5–45): Off(1.0/0.0), Light(4.0/0.40), **Balanced(2.5/0.70, default** :3), Smooth(1.5/1.00), Very Smooth(0.9/1.20), each with position/rotation deadzones applied pre-filter (Off :11–12, Light :19–20, Balanced :27–28, Smooth :35–36, Very Smooth :43–44); reset on disable and on preset change (`motion_smoother.py` :30–36, :19–27).

**30 Hz loop:** `config.yaml` :4 `fps: 30` (default also 30 in `src/telerobot/config.py` :43, :192); enforcement via `precise_sleep(max(1.0/cfg.fps − elapsed, 0.0))` deadline at `cli.py` :1123 — **on overrun the term clamps to 0, so the loop silently runs SLOWER with no watchdog** [RI]. Loop fps logged every 100 iterations (`src/telerobot/logger.py` `TIMING_INTERVAL = 100`, :5, :33).

**Safety behaviors:**
- Input loss → **pause only** (no motion, no reset): the loss transition discards the frame (`cli.py` :52–63) and `Controller.release_teleop_input` (:140–145) calls `reset_input_state` on all mapper steps, clearing latch/wrist-roll/smoother state.
- Malformed/NaN packets are treated as input loss, not exceptions (`controller.py` :189–202 `_valid_controller_observation` → `release_teleop_input`).
- Robot comm failure (ConnectionError/TimeoutError): retry ≤ 5 at 0.25 s **and immediately DISCARD the current episode**, then exit the loop (`cli.py` :876–906; `robot_io_failure_limit = 5` :571; `time.sleep(0.25)` :905).
- Soft reset: interpolated **5 s / 60 steps** with per-joint stall detection (`controller.py` :261–355 and `BiController` :418–508; `duration_s=5.0, steps=60, stall_window=8`, :263–265). Trigger = right thumbstick click held 1 s with 8 s cooldown (`controller-axes.js` :44–48 `thumbstickResetHoldMs=1000`, `thumbstickResetCooldownMs=8000`; backend gate `_reset_request_allowed … elapsed_s > 8.0`, `cli.py` :42–45).
- HMAC-signed, one-shot, server-executed pose reset (`websocket_server.py` ~:775–932: `RESET_REQUEST_KEYS` :27–30, `GRIPPER_REQUEST_TTL_SECONDS = 30.0` :40, single-use `_used_reset_requests`/`_used_dataset_pose_requests` :167, :720–732, blocked while recording :775–778).
- Shutdown `finally`: clear input/latches, discard the open episode, finalize dataset, stop services (`cli.py` :1143–1148 and surroundings).
- **No software e-stop** — external hardware assumed; `README.md` :357 requires validation *"with the arm unloaded and the emergency stop reachable"* [VF-code].

### 1.6 Recording / dataset path [VF-code]

- The WSL backend owns recording. `src/telerobot/dataset/dataset.py` delegates to lerobot `LeRobotDataset` (:9, :143/:151); features come from `make_default_processors` (:78, :101) + `aggregate_pipeline_dataset_features` over the robot/action processor pipelines (:105–113). Keys: `action`, `observation.state` (compact float32 vector + joint names via `JOINT_ORDER`), `observation.images.<camera>` (video), per-frame `"task"` (single fixed string `cfg.dataset.single_task`, :226).
- **Software H.264 encoder forced**: `RECORDING_VIDEO_CODEC = "h264"`, `preset="veryfast"`, `extra_options={"bf": 0}` (:28–36) to avoid NVENC-probe failure under WSL.
- Resume reopens existing `meta/info.json` (:123–151). Local root `datasets/recorded/<name>`.
- Episode lifecycle in `cli.py` ~:712–867 driven by the FramePacket `action` field: `start_episode` (refused if policy active :781–784 / no dataset :786 / finalized :788; resets camera recording queues), `stop_episode` → save (:808+), `discard_episode` → clear buffer (:831+), `save_dataset` → `finalize_dataset` (:856) + optional `push_to_hub(tags=["TeLeRobot"])` (`dataset.py` :255). Repeated dataset-control pulses never fall through to teleop (`cli.py` :859–867).
- `reset_after_recording` closes the episode **before** any robot move: `_close_episode_before_reset` (`cli.py` :66–90 — note: this is the actual function name; the earlier investigation draft called it `_close_episode_before_recording`, which does not exist).
- **No per-frame source timestamps, control-mode, or camera-frame identity are stored** — documented in `README.md` :471–472: *"source frame identity or capture timestamp, so Deep Validation explicitly marks true source-camera freshness as unavailable."* Camera cadence telemetry is computed (`camera_runtime.py` `update_recording_camera_cadence` :180 ff.; the :125–178 range is `update_camera_fps_estimate`) but not persisted.
- **Cameras:** Windows-native bridge `launcher/camera_bridge_windows.py` — per-camera localhost MJPEG HTTP server (`/video.mjpg`, ready line :674), token-file auth (`consume_token_file` :79, `_authorized` :563–567), WinRT/MSMF capture (`_open_camera` :361, `_loop_winrt` :416). Consumed in WSL by `src/telerobot/camera_runtime.py` `LatestUrlCameraReader` (:569) / `_NativeMjpegReader` (:472; JPEG SOI/EOI marker parse :509–516), with blake2b exact-duplicate suppression (:120), a ≤2-frame jitter buffer ("keep at most one fresh frame in reserve", :444–449), `RECORDING_FRAME_QUEUE_SIZE = 4` (:23), and a black placeholder on miss (never marked fresh, :429–444).
- **Validation tiers:** quick = `meta/info.json` summary + `scripts/audit_dataset_motion.py` finite-value checks (:18) / task-metadata integrity (:44–52) + `inference_start_pose` recorded-medoid target (:122–164, method `recorded_medoid_nearest_component_median`); deep = `scripts/validate_dataset.py` per-frame via the same `LeRobotDataset` loader, fail-fast after 10 frame failures (:804–821), decoded-FPS / duplicate-% per camera (:262–291, :1062), and the `--structure-only` publication gate used by fusion (:7).
- **Fusion:** `launcher/dataset_fusion.py` controller + `scripts/fuse_datasets.py` worker; merges ≥2 local LeRobot datasets (`"at least two datasets are required"` :197–198; unique :676–677) via upstream `merge_datasets`/`split_dataset` (`fuse_datasets.py` :182, :202, :215); modes `all|equalized` with seeded RNG (:195–197, :303–304); writes `meta/telerobot_fusion.json` provenance manifest (:252, :293); asserts the task union is preserved (:148–160, :224–225); offline-only (`HF_HUB_OFFLINE=1`, `HF_DATASETS_OFFLINE=1` :26–27); atomic publish of validated output (`dataset_fusion.py` :389); disk-space reservation with mode-dependent multiplier (:283–301); cancellable owned subprocess (`terminate_process` injection :400, process-tree termination + exit proof :784, :963–991).

### 1.7 Policy / teleop interlocks (current model) [VF-code]

OWNERSHIP IS EXCLUSIVE — enforced as a chain, not one gate:
- Policy session start (`websocket_server.py` `_start_policy_session` :420–488) → forces `local_only=True` (:480), clears controller input with `require_rearm=True, notify_loss=True` (:481–482), and returns `policy_blocked_while_recording` if recording is active (:461–466).
- The 30 Hz loop sets `camera_server.inference_only = inference_only or teleop_device.is_policy_active()` (`cli.py` :576–577), which makes the WebXR page server reject non-local page requests (`src/telerobot/server/webxr_server.py` :318 — `if self.inference_only and request.remote not in {"127.0.0.1", "::1"}` → 503) — remote Quest clients can neither load the UI nor hold a WS slot (remote peers closed 1008).
- Teleop dispatch is `is_policy_active`-gated for `start_episode` (`cli.py` :781–784). *Refinement found during verification:* the WS server's `_store_controller_observation` (:327–353) has no explicit "policy active" check — the mutual exclusion relies on the local_only lockdown, input clear + rearm, and the fact that the launcher's helper (not the browser) is the localhost policy client [VF-code; RI on residual reasoning]. A hypothetical local WS client could still claim ownership after a neutral re-arm while a policy session exists; treat this as a known enforcement subtlety, not a contradiction of the documented rule in `.agents/AGENTS.md` that policy *"must remain mutually exclusive with VR teleoperation, recording, reset, and other motor operations"* (:12–17).
- Recording becoming active **stops the policy session**: `set_dataset_state` releases it (:215–220) and each incoming signed `policy_action` re-checks recording state (:553–559).
- Policy session expires on inactivity: `POLICY_SESSION_TIMEOUT_SECONDS = 35.0` (:49, expiry check :413, :1191).
- `.agents/AGENTS.md` (:14, :93) + README: Stop Policy / disconnect / inference failure stop motion, and **killing the backend is the de-facto E-STOP** (*"E-STOP kills the backend before bounded helper cleanup"*).

### 1.8 30 Hz safety / control requirements

- README:319–335 — *"The normal control loop retains the configured 30 Hz robot command cadence"*; camera cadence must never substitute; controller freshness uses the **server** monotonic clock (no client timestamps); 300 ms expiry → pause + rearm (:331–335). README:440 confirms the VLA 30 Hz chunk path *"remains explicitly gated until"* validation. [VF-code]
- Controller input must arrive at ≥ ~3.3 Hz (0.3 s timeout, §1.4) [VF-code].
- Policy actions are signature- and sequence-checked (`POLICY_ACTION_KEYS`, :490–580); controller frames are **not** sequence-checked (§3 H5) [VF-code].
- `precise_sleep` is Windows-accurate: upstream `lerobot/utils/robot_utils.py` uses sleep-then-spin for the final ≤10 ms on Windows and a plain sleep on Linux [VF-up].

---

## 2. SO-101 models — factual deployability table

Evidence classes (one per model): **A** = genuinely demonstrated on SO-101 (first-party docs/blog/tutorial); **B** = SO-100/101-compatible (official SO-100 rollout evidence or SO-101 URDF/consolidated drivers); **C** = merely implemented in LeRobot (no robot-class evidence); **D** = community-only; **E** = speculative / nonexistent.

| # | LeRobot identifier (type / pretrained id) | Exists @ pinned v0.6.0? | Latest v0.6.1 | Evidence class | Pretrained ckpt | Train/finetune | Rollout requirements | Optional deps | Approx VRAM (official guide @BS8) | Approx GB | License (code / weights) | TeLeRobot integration point | Known blockers |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `act` | Yes | Yes | A | none common; per-task | train from scratch | single mode, images+state | built-in | 2–6 GB | small | Apache-2.0 | `POLICY_REGISTRY` entry, `rollout_supported=True` [VF-code] | none — already integrated |
| 2 | `diffusion` | Yes | Yes | A | per-task bases rare | scratch training | single mode | built-in | 8–14 GB | small | Apache-2.0 | registry entry, rollout on [VF-code] | pretrained bases rare |
| 3 | `smolvla` / `lerobot/smolvla_base` | Yes | Yes | A | yes (`smolvla_base`, ~0.91 GB) | fine-tune | CUDA enforced; chunk mode — **gated off** | `lerobot[smolvla]` | 10–16 GB @BS8; 3.93 GB @BS1/SGD | ~0.91 | Apache-2.0 on card family; base card shows **no license tag** [VF-up; RI caveat] | registry + DLC env; rollout gated False [VF-code] | chunk delivery disabled until verified; no hardware validation record |
| 4 | `pi0` / `lerobot/pi0_base` | Yes | Yes | B | yes (~14.0 GB, 4B F32) | fine-tune realistic | CUDA, bfloat16; chunk — gated | `lerobot[pi]` | 24–40 GB class (24 GB "tight at BS1") | ~14.0 | code Apache-2.0; **weights under Gemma Terms** [VF-up] | registry + DLC env (`lerobot[pi]`) [VF-code] | ≥24 GB GPU violates consumer tier; gated PaliGemma tokenizer |
| 5 | `pi05` / `lerobot/pi05_base` | Yes | Yes | B-leaning-A | yes (~14.5 GB, 4B) | fine-tune | + quantile stats, relative actions, RTC train+inference | `lerobot[pi]` | docs quickstart "sized for a single 80GB GPU" | ~14.5 | code Apache-2.0; Gemma weight terms; gated tokenizer | **NOT in registry today** [VF-code] | 24–40 GB+ VRAM; extra data-prep step |
| 6 | `pi0_fast` / `lerobot/pi0fast-base` | Yes | Yes | C | yes (~11.7 GB) | fine-tune | autoregressive | `lerobot[pi]` | 24 GB class | ~11.7 | HF repo tagged **gemma** [VF-up] | would need registry entry | no first-party SO-101 demo |
| 7 | `molmoact2` / `lerobot/MolmoAct2-SO100_101-LeRobot` | **Yes** (dir present at tag [VF-up]) | Yes | A | yes, zero-shot SO-100/101 ckpt (~21.8 GB, 5B) | FFT/LoRA/freeze-expert | `--policy.path` + `--rename_map` cam0/cam1; joint-frame calibration warning | `lerobot[molmoact2]` | inference ~12 GB bf16 (v0.6.0 blog); LoRA on 24 GB | ~21.8 | code Apache-2.0 + Ai2 Responsible-Use framing (RUG sentence ≠ Apache clause [RI]); HF weights repo **no license tag** [VF-up absence] | new `PolicySpec` + `OptionalPolicyTarget` [AR] | rename_map wiring; baked-in old-convention fixes; license disclosure |
| 8 | `multi_task_dit` | Yes (PR #2545, 2026-03-27 [VF-up]) | Yes | C/D | **none** (author-stated) → scratch only | train from scratch | single/multi-task DiT | `lerobot[multi_task_dit]` | 8–14 GB (~450M) | model only | Apache-2.0 | registry entry possible | no pretrained weights; community runs only (e.g. aswinkumar99 ckpts) |
| 9 | `groot` / `nvidia/GR00T-N1.7-3B` | Yes | Yes | A (capability: official SO-101 walkthrough) | yes (~6.91 GB, 3B) | fine-tune | dataset **v3.0**; rollout via path | `lerobot[groot]` | 24–40 GB (demo RTX Pro 6000) | ~6.91 | **LICENSE §3.3 non-commercial research/evaluation only** [VF-up] | — | license = hard gate against default optional status; N1.5 dropped |
| 10a | `xvla` | Yes | Yes | A-doc / B-community | yes (~0.9B) | fine-tune | bimanual SO-101 action mode documented | extra [UV] | 24–40 GB class | ~3.5 [UV] | Apache-2.0 | would need registry entry | community-only real runs (fabono/xvla_so101_black) |
| 10b | VLA-JEPA | Yes (v0.6.0 era) | Yes | D | community | LoRA | — | [UV] | [UV] | [UV] | [UV] | — | community SO-101 LoRA only (shubham4413) |
| 10c | EO-1 / EVO1 / Wall-X / FastWAM / LingBot-VA | Yes (shipped v0.6.0) | Yes | C unless stated | mixed | — | — | — | [UV] | [UV] | mixed | — | no SO-101 evidence; Wall-OSS fine-tuned on real SO-101 in the same single study [UV] |
| 11 | OpenVLA-OFT | **No** | No | E-for-integration | yes (moojink) | ≥25.6 GB fine-tune | RLDS data path — incompatible | n/a | ≥25.6 GB | [UV] | MIT | rejected: requires model-specific machinery [AR] | maintainer states LeRobot-style loaders unsupported [VF-up] |
| 12 | Ernie-VLA | **No** — no policy at tag v0.6.0 policies dir; HF search empty [VF-up] | No | E | — | — | — | — | — | — | — | — | does not exist |

**Per-model notes (facts + links):**

1. **ACT** (`--policy.type=act`): class A — official `il_robots` tutorial runs on so101; TeLeRobot rollout supported. Train 2–6 GB VRAM; ~52M params is community-stated [UV-official]. Apache-2.0. Single-task only (the dataset `task` is a fixed string; language is not consumed by the model). No blockers — already integrated [VF-code]. Links: https://huggingface.co/docs/lerobot/il_robots , https://github.com/huggingface/lerobot/tree/main/src/lerobot/policies/act
2. **Diffusion** (`--policy.type=diffusion`): class A — documented via the il_robots record+rollout tutorials; mature. Train 8–14 GB. Apache-2.0. Pretrained per-task bases are rare → scratch training is the norm. Integrated; rollout supported. Link: https://github.com/huggingface/lerobot/tree/main/src/lerobot/policies/diffusion
3. **SmolVLA** (`smolvla` / `lerobot/smolvla_base`; `source=path` in TeLeRobot [VF-code]): class A — official launch blog with real SO-101 tasks; official docs give fine-tune commands and `lerobot-rollout --robot.type=so101_follower`; the card claims 7,221+ fine-tunes. 450M params; ~0.91 GB weights (HF tree API sum). Train 10–16 GB @BS8; 3.93 GB @BS1/SGD per the hardware guide; CUDA required (TeLeRobot spec enforces `device="cuda"` [VF-code]). `lerobot[smolvla]` extra; needs images + task + transformers/num2words/accelerate. License: Apache-2.0 stated on the card family / downstream cards; the `smolvla_base` card itself shows **NO license tag** [VF-up; RI caveat]. TeLeRobot: DLC env exists; **rollout gated False until hardware-validated** [VF-code]. Blockers: VLA chunk delivery disabled "until verified" (`scripts/run_policy_rollout.py` :94–98), no hardware validation record (`docs/FINAL_HARDWARE_VALIDATION.md` exists and awaits it [VF-code]). Links: https://huggingface.co/lerobot/smolvla_base , https://huggingface.co/blog/smolvla , https://huggingface.co/docs/lerobot/smolvla , https://huggingface.co/api/models/lerobot/smolvla_base/tree/main
4. **Pi0** (`pi0` / `lerobot/pi0_base`): class B — model-card real-world rollout uses `so100_follower`; SO-100/101 drivers are consolidated [RI]. 4B F32, ~14.0 GB. Fine-tune-only realistically; `--policy.train_expert_only=true` is a memory option (TeLeRobot override key exists [VF-code]); 24–40 GB VRAM class (24 GB "tight at BS1" per guide); `lerobot[pi]` extra; PaliGemma tokenizer **GATED** (accept Google terms + `hf login`) per the pi05.mdx Tip. LICENSE: docs say "Apache 2.0, consistent with OpenPI", but HF cards tag **gemma** — definitive reading: code Apache-2.0, weights under Gemma Terms (commercial fine-tune redistribution permitted with ToU §3.2 pass-through + NOTICE) [VF-up](https://raw.githubusercontent.com/Physical-Intelligence/openpi/main/LICENSE_GEMMA.txt). TeLeRobot: DLC env exists (`lerobot[pi]`), rollout gated [VF-code]. Blockers: ≥24 GB GPU (violates the consumer-PC tier), gated tokenizer. Links: https://huggingface.co/lerobot/pi0_base , https://huggingface.co/docs/lerobot/pi0 , https://github.com/Physical-Intelligence/openpi
5. **Pi0.5** (`pi05` / `lerobot/pi05_base`): class B-leaning-A — official docs; 423 HF fine-tunes; ONE independent real-SO-101 4-task study (arXiv:2606.08881) reports pi0.5 as the best VLA overall — single group, unreplicated [UV-replicated]. ~14.5 GB, 4B. Requires quantile statistics (`lerobot-edit-dataset recompute_stats`) + relative actions; RTC at train **and** inference; docs quickstart "sized for a single 80GB GPU"; same gated tokenizer + Gemma weight license. **Not in the TeLeRobot registry today** [VF-code]. Blockers: 24–40 GB+ VRAM, extra data-prep step. Links: https://huggingface.co/lerobot/pi05_base , https://huggingface.co/docs/lerobot/pi05 , https://arxiv.org/abs/2606.08881
6. **pi0_fast** (`pi0_fast` / `lerobot/pi0fast-base`): ~11.7 GB, HF `gemma` tag, autoregressive decoding, no first-party SO-101 demo (class C).
7. **MolmoAct2** (`molmoact2` / zero-shot `lerobot/MolmoAct2-SO100_101-LeRobot`): class A — official SO-100/101 zero-shot checkpoint + docs; merged into LeRobot 2026-05-28; **the policy dir is present at tag v0.6.0** [VF-up](https://api.github.com/repos/huggingface/lerobot/contents/src/lerobot/policies/molmoact2?ref=v0.6.0). 5B, ~21.8 GB; inference ~12 GB bf16 (v0.6.0 blog); LoRA fine-tune on 24 GB; FFT/LoRA/freeze-expert training modes; LIBERO 98.25%. `lerobot[molmoact2]` extra. Rollout: `lerobot-rollout --policy.path=…` with `--rename_map` for cam0/cam1; **joint-frame calibration warning — old-convention fixes are baked into the converted checkpoint** [VF-up]. License: code Apache-2.0 + Ai2 Responsible-Use framing (the RUG sentence is not an Apache clause [RI]); the HF weights repo shows **no license tag** (upstream allenai/MolmoAct2-SO100_101 also untagged) [VF-up absence]. Links: https://huggingface.co/docs/lerobot/molmoact2 , https://huggingface.co/lerobot/MolmoAct2-SO100_101-LeRobot , https://github.com/allenai/molmoact2 , https://huggingface.co/blog/lerobot-release-v060
8. **MultiTaskDiT** (`multi_task_dit`): class C/D — official code+docs merged in PR #2545 on 2026-03-27 [VF-up]; **no pretrained base weights** (author-stated) → from-scratch only; community SO-101 training runs exist (e.g. aswinkumar99 checkpoints); ~450M; 8–14 GB; `lerobot[multi_task_dit]`; Apache-2.0. Link: https://huggingface.co/docs/lerobot/multi_task_dit
9. **GR00T N1.7** (`groot` / `nvidia/GR00T-N1.7-3B`): class A for capability — the official NVIDIA↔HF blog shows a real SO-101 collect→train→rollout walkthrough (RTX Pro 6000) — BUT the **bundled LICENSE §3.3 restricts use to non-commercial research/evaluation** [VF-up](https://huggingface.co/nvidia/GR00T-N1.7-3B/raw/main/LICENSE). ~6.91 GB; requires dataset v3.0; 24–40 GB VRAM; N1.5 dropped. Record the license as a hard gate against making it a default optional model. Link: https://huggingface.co/blog/nvidia/nvidia-isaac-teleop-and-gr00t17-in-lerobot
10. **X-VLA** (`xvla`): docs include a bimanual SO-101 action mode/example; ~0.9B, Apache-2.0; class A-doc/B-community (fabono/xvla_so101_black community runs); 24–40 GB class. **VLA-JEPA**: community SO-101 LoRA (shubham4413), class D. **EO-1/EVO1/Wall-X/FastWAM/LingBot-VA** shipped in v0.6.0 — class C unless stated; Wall-OSS was fine-tuned on real SO-101 in the same single study [UV].
11. **OpenVLA-OFT**: class E-for-integration — **not in LeRobot**; RLDS data path; the maintainer states LeRobot-style loaders are unsupported [VF-up](https://github.com/moojink/openvla-oft/issues/152); ≥25.6 GB fine-tune; MIT. Document as rejected (requires model-specific machinery).
12. **Ernie-VLA**: **does not exist** — no policy at the tag-v0.6.0 policies dir; HF search empty [VF-up].
13. **Honorable mentions as teleop (not policy) evidence:** homunculus glove/arm teleoperators — released but niche [UV maturity]; LeLab browser GUI supports SO-ARM101 (external repo https://github.com/huggingface/leLab); XLeRobot/LeKiwi mobile-base ecosystem builds on SO-100/101 arms.

**Deployability summary by evidence class:**

- **A (demonstrated on SO-101):** ACT, Diffusion, SmolVLA, MolmoAct2 (zero-shot ckpt), GR00T N1.7 (capability; license-gated), MultiTaskDiT partially via community (→C/D), X-VLA (docs only).
- **B (SO-100/101-compatible):** Pi0, Pi0.5 (B-leaning-A: one unreplicated study [UV]).
- **C (implemented, no robot evidence):** pi0_fast, EO-1, EVO1, Wall-X, FastWAM, LingBot-VA.
- **D (community-only):** MultiTaskDiT runs, VLA-JEPA LoRA, X-VLA community.
- **E (speculative/nonexistent for this stack):** OpenVLA-OFT integration, Ernie-VLA.

Ranking by subjective quality is **intentionally omitted**; deployment decisions hinge on hardware tier + license + rollout-readiness facts above.

**TeLeRobot generic-exposure analysis [VF-code]:** any LeRobot-registered policy **loads** generically in the rollout helper via `get_policy_class(type).from_pretrained` (`scripts/run_policy_rollout.py` :104), but rollout is **whitelist-gated** (`rollout_supported`, :94–98 + `launcher/policy_pose_controller.py` :295), the 6-DOF joint vector and camera map are hard-coded (§1.3), and `execution_mode`/queue parameters are per-spec. So exposing a new policy = adding a `PolicySpec` entry (+ optional `OptionalPolicyTarget`); enabling rollout for chunk-mode VLAs additionally requires re-enabling chunk delivery **with hardware validation** (Appendix A). [VF-code]

---

## 3. Quest teleoperation / IK — hardening register

**Intro.** The current pipeline is verified as latched-delta clutch + LeRobot 0.6.0 EE processor chain + One€ + 30 Hz (§1.5). Upstream comparison anchors: the official LeRobot↔NVIDIA `examples/isaac_teleop_to_so101` is present at tag v0.6.0 [VF-up](https://github.com/huggingface/lerobot/tree/v0.6.0/examples/isaac_teleop_to_so101) and uses the **identical** processor chain with constants FPS=30, MAX_EE_STEP_M=0.1, IK_ORIENTATION_WEIGHT=0.01, a clamp-not-raise policy, hold-latch, asymmetric home (position from measured FK, orientation from last commanded) and `_wait_for_xr_controller()` before motion [VF-up](https://raw.githubusercontent.com/huggingface/lerobot/main/examples/isaac_teleop_to_so101/common.py). Isaac Teleop's `SO101ClutchRetargeter` documents the no-teleport invariant + a pending-latch sentinel [VF-up](https://nvidia.github.io/IsaacTeleop/main/references/retargeting/so101.html).

**Upstream v0.6.0 chain semantics (verified from tag source [VF-up](https://raw.githubusercontent.com/huggingface/lerobot/v0.6.0/src/lerobot/robots/so_follower/robot_kinematic_processor.py)):**
- `EEReferenceAndDelta`: rising-edge latch; **holds the last command while disabled**; `end_effector_step_sizes` are MULTIPLICATIVE SCALES, not clamps; rotation unscaled by them.
- `EEBoundsAndSafety`: silent `np.clip`, **position-only**, against `end_effector_bounds`; `max_ee_step_m` is checked against the **last-commanded** position (not the measured one); default `raise_on_jump=True` raises `ValueError` (docstring: `False` is *"the safer choice for live teleoperation"*).
- `GripperVelocityToJoint`: integrates on the measured gripper assuming it is the LAST joint (upstream TODO); not dt-scaled (`speed_factor` ≈ units/frame).
- `InverseKinematicsEEToJoints`: warm-starts from **measured** joints by default; **no try/except, no solver status — the placo `solve()` return is ignored**; joint limits are enforced only by placo's URDF-loaded inequalities (the constructor never calls `enable_joint_limits` — defaults are on) [VF-up kinematics.py]; degrees-norm assumption [RI from `so_follower.py`].
- TeLeRobot passes `end_effector_bounds ±1.0` and `max_ee_step_m=0.20` with **no `raise_on_jump` argument** → the upstream default raise behavior is in effect [RI — verify call site during implementation].

**Register template:** each item lists current behavior (+ ref) / upstream behavior (+ link) / proposed minimal change / expected benefit / safety effect / regression risk / tests / hardware validation / complexity / architecture effect.

### H1 — `raise_on_jump=False` on `EEBoundsAndSafety`
- **Current [VF-code]:** `src/telerobot/controller/vr_processor.py` :324–327 constructs `EEBoundsAndSafety(end_effector_bounds=…, max_ee_step_m=…)` with no `raise_on_jump` → default raise applies.
- **Upstream [VF-up]:** `raise_on_jump=False` documented as "the safer choice for live teleoperation" (tag `robot_kinematic_processor.py`, link above).
- **Change:** add `raise_on_jump=False` at the construction site (1–2 lines) + unit test.
- **Benefit:** one glitched frame currently raises inside the 30 Hz loop instead of being rate-limited by the step clamp [RI].
- **Safety effect:** safety-positive (clip instead of exception). **Regression risk:** very low. **Tests:** unit test that an oversized jump is clipped, not raised. **Hardware:** none required. **Complexity:** trivial. **Architecture effect:** none.

### H2 — `max_relative_target` joint-space backstop
- **Current [RI]:** absent from the TeLeRobot chain (no `max_relative_target` usage in `vr_processor.py` / `controller.py` paths).
- **Upstream:** the option exists at v0.6.0 in the SOFollower / send-action layer.
- **Change:** pass `max_relative_target` when constructing the follower / at the `send_action` boundary; small config+construction change.
- **Benefit / safety:** an independent last line of defense against silent IK best-fit jumps (IK returns a "solution" even when wrong [VF-up chain semantics]). **Regression risk:** low (may clamp legitimate fast moves — tune threshold). **Tests:** unit + integration. **Hardware:** bench-bot sweep. **Complexity:** small. **Architecture effect:** none.

### H3 — IK FK-verification
- **Current [VF-code]:** `SORobotKinematics` (`src/telerobot/controller/kinematics.py` :15–45) trusts placo output; upstream `solve()` return is ignored [VF-up].
- **Upstream:** provides **no** convergence signal at all [VF-up].
- **Change:** after solve, compute FK(commanded q) and compare EE pose error against a target; on excess → hold last-good action + log. Pattern reference: kabilankb post-IK FK check [VF-up](https://github.com/kabilankb/SO-101-VR-Control).
- **Benefit:** catches silent IK failure. **Safety effect:** strictly additive (fail-to-hold). **Regression risk:** false positives near singularities could freeze motion — threshold tuning needed. **Tests:** unit (synthetic pose error), bench-bot. **Hardware:** yes (singular-pose sweep). **Complexity:** medium. **Architecture effect:** wrapper-local; keeps upstream chain untouched.

### H4 — Trigger-neutral rearm
- **Current [VF-code]:** `_is_neutral_controller_observation` (`src/telerobot/server/websocket_server.py` :287–300) checks only `enabled` + `joystickX`; gripper `trigger` is unchecked → gripper velocity can snap at rearm. The Quest frontend masks this (trigger is released while un-grabbing); a phone client might not (§5).
- **Upstream:** N/A (ownership/rearm is TeLeRobot-specific).
- **Change:** include `trigger ≈ released value` in the neutrality predicate + test.
- **Benefit/safety:** removes a documented snap at rearm. **Regression risk:** low. **Tests:** extend `tests/test_controller_input_safety.py` harness. **Hardware:** confirm gripper feel. **Complexity:** small. **Architecture effect:** prerequisite for phone clients (§5).

### H5 — Frame sequencing / dedup on the teleop path
- **Current [RI/VF-code]:** controller frames carry no id/timestamp; latest-wins overwrite at `websocket_server.py` :351; the 30 Hz poll can consume one frame twice. The **policy** path already sequence-checks (`POLICY_ACTION_KEYS` + sequence at :38, :490–580).
- **Change:** client-side monotonic counter + server-side reject of non-increasing sequence for controller frames (mirror policy discipline).
- **Benefit:** eliminates double-consume; enables staleness/diagnosis. **Safety:** neutral-positive (rejects replays). **Regression risk:** moderate — every client must be updated (browser yes; phone must adopt §1.4 contract). **Tests:** protocol conformance in `test_controller_input_safety.py` patterns. **Hardware:** none. **Complexity:** medium. **Architecture effect:** formalizes the FramePacket contract (§7 Phase 0).

### H6 — `runtime_settings` ownership/auth
- **Current [VF-code]:** any connected browser can change precision scale / smoothing preset / gripper mode mid-session with no ownership or signature (`websocket_server.py` :1119–1157).
- **Change:** gate to the current `_observation_owner` or require the launcher token.
- **Benefit:** closes a control-plane gap (non-owner can silently change scaling). **Safety:** additive. **Regression risk:** low. **Tests:** unit (non-owner rejected). **Hardware:** none. **Complexity:** small. **Architecture effect:** strengthens §1.4 contract; prerequisite for phone (§5).

### H7 — No-teleport latch invariant hardening
- **Current:** neutral rearm after input loss (§1.4) approximates the invariant. **Upstream:** Isaac `SO101ClutchRetargeter` documents the no-teleport invariant + pending-latch sentinel [VF-up](https://nvidia.github.io/IsaacTeleop/main/references/retargeting/so101.html).
- **Change:** adopt explicit pending-latch semantics — after any stale-input loss **during** a grip engagement, force a fresh reference latch before motion may resume; add a regression test that a released-while-stale grip cannot replay accumulated deltas.
- **Benefit/safety:** prevents accumulated-delta teleports after stalls. **Regression risk:** low-medium (mapper state machine). **Tests:** synthetic sequence test. **Hardware:** bench-bot. **Complexity:** medium. **Architecture effect:** mapper-local.

### H8 — Dead / unused state and misleading documentation
- `has_initial_position` is written at `src/telerobot/controller/controller.py` :50, :297, :355, :361, :372, :452, :508, :518, :548 but **never read by production code** (grep-verified; only `tests/test_controller_input_safety.py` :222/:231/:279 touches it) [VF-code — corrected from "never read at all"].
- Sender vs backend comment mismatch: browser sends ~60 Hz/hand (16 ms throttle, `controller-axes.js` :84 — comment says "~60fps"), while the **backend** comment claims ~30 Hz (`websocket_server.py` :42) [RI mismatch].
- Double latching (browser grab-yaw at `controller-axes.js` :245–263 **plus** backend latch at `vr_processor.py` :183–194) should be documented as one contract or collapsed to backend-only [AR].
- `config.yaml` `arms.right.type: so100` (:18) vs the SO-101 URDF alias in `kinematics.py` :42–45 — confirm intentional [RI].
- **Change:** docstring/comment fixes + delete or wire the dead field. **Complexity:** trivial. **Risk:** none. **Tests:** none beyond existing suite.

### H9 — Runtime scale inconsistency (`5:1`)
- **Current [VF-code]:** `src/telerobot/config.py` accepts `5:1 Surgery` (:24, :28 → scale 0.2), but the runtime whitelist implements only 1:1/2:1: `precision_mode_to_runtime_scales` (`src/telerobot/cli.py` :148–155) maps only `2:1` else 1.0, and `websocket_server.py` :1137–1145 accepts only `"1:1 (Normal)"` / `"2:1 (Delicate)"`.
- **Change:** either wire 5:1 through both whitelists or remove it from the config schema.
- **Benefit:** honest settings surface. **Risk:** trivial. **Tests:** unit on the mapping function. **Complexity:** trivial.

**Section closing.** The incremental (latched-delta) clutch is **KEEP** — every mature stack uses it and raw absolute mapping is documented as teleporting [VF-up]. Isaac/CloudXR adoption as a dependency is **REJECTED**: proprietary CloudXR SDK, Linux-x86_64-only wheels, RTX requirement, Isaac Lab 3.0 pre-GA, and the sim demos record HDF5 with **no LeRobot-format export** for the SO-101 stack task [VF-up](https://nvidia.github.io/IsaacTeleop/main/getting_started/lerobot/data_collection_sim.html). No published end-to-end WebXR→motor latency numbers exist for any SO-101 stack [UV]; published sub-budgets (USB adb-reverse ~1 ms; Wi-Fi p50 7.6 ms / p95 130 ms, self-measured) justify keeping USB-first guidance + staleness gates [VF-up content, low authority].

---

## 4. Correction Takeover / HIL

**Upstream facts (all at pinned v0.6.0 unless noted) [VF-up]:** the `lerobot-rollout` CLI + strategies base/sentry/highlight/episodic/dagger are present at tag v0.6.0 (PR #3413; note actual path `src/lerobot/rollout/strategies`, not `src/lerobot/strategies`) [https://api.github.com/repos/huggingface/lerobot/tree/v0.6.0/src/lerobot/strategies]. DAgger = a RaC state machine AUTONOMOUS↔PAUSED↔CORRECTING; takeover devices: leader arm (Space pause/resume, Tab correction, Enter push, ESC stop) or PCsensor foot pedal; two recording modes (`record_autonomous=true` continuous with tagging vs corrections-only, 1 correction = 1 episode); a per-frame boolean `intervention` column written via `dataset.add_frame` — **confirmed in the v0.6.0 file itself** [VF-up](https://raw.githubusercontent.com/huggingface/lerobot/v0.6.0/src/lerobot/rollout/strategies/dagger.py). Smooth handover (#3506, v0.6.0) drives ACTUATED leaders to follower pose before takeover — leader-specific, not applicable to Quest; BiSO/#4028 + smooth-handover flags #4159/#4160 landed in v0.6.1. The official HIL guide names compatible teleoperators `so_leader` / `bi_so_leader` / `bi_openarm_mini` and documents a collect→merge→**plain fine-tune** loop (ACT/Diffusion standard; Pi0/Pi0.5/SmolVLA via the released `--inference.type=rtc`) [VF-up](https://raw.githubusercontent.com/huggingface/lerobot/v0.6.0/docs/source/inference.mdx), https://github.com/huggingface/lerobot/blob/main/docs/source/hil_data_collection.mdx. HIL-aware **training** exists only for RL (HIL-SERL released: `hil_processor.InterventionActionProcessorStep`, `rl/actor.py`, gamepad-trigger/space takeover; the SO-101 leader is noted as smoother to backdrive than the gearless SO-100) [VF-up](https://github.com/huggingface/lerobot/blob/v0.6.1/docs/source/hilserl.mdx). **No IL training-side consumption of the intervention column was found** (code-search negative) → the column is annotation/filter metadata [VF-up absence + RI]. Format facts: LeRobot datasets are format v3.0 at the tag; custom per-frame columns via `add_frame`/`add_features` (multi-dimensional fix #4246 landed in 0.6.1); per-episode tasks lists support task switching; language columns (`language_persistent`/`language_events`, styles incl. "interjection") + `lerobot-annotate` released in 0.6.0 [VF-up]; RA-BC + reward-model labeling released 0.6.0 (adjacent, not takeover).

**TeLeRobot current conflict [VF-code]:** policy ↔ teleop ↔ recording are mutually exclusive by design (§1.7): teleop dispatch is gated while a policy is active (`cli.py` :576–577 forces `inference_only` via `is_policy_active()`, :781 refuses `start_episode`; server-side lockdown `websocket_server.py` :461–488); starting a policy forces `local_only` and clears controller input requiring neutral re-arm; recording blocked while policy active (:461–466) and policy stopped when recording starts (:215–220, :553–559); rollout records **nothing** (no dataset code in `run_policy_rollout.py`, §1.3). (Verification refinement: exclusivity is enforced by lockdown+rearm+episode-state checks rather than a single "discard teleop while policy" branch — see §1.7.)

**Proposed v1 flow (target design — documentation only, [AR]):**
1. Policy rolls out exactly as today.
2. **Takeover** = a Quest button intent (new field or button convention on the FramePacket) → under the existing `robot_action_lock`: signed `stop_policy` via the EXISTING session-stop path + session invalidation (sequence/TTL already guarantee late policy actions are rejected) → grant controller ownership with forced neutral re-arm → human corrections ride the existing teleop + IK path untouched.
3. **Recording:** a new backend-side rollout recording writing standard `LeRobotDataset` frames with `intervention: bool` (true during human correction; autonomous frames per chosen mode), reusing the existing episode lifecycle, comm-failure discard, and the `reset_after_recording` close-before-move rule.
4. **Resume** = operator-confirmed re-run of the EXISTING signed `start_policy` handshake incl. all interlocks (no new lighter resume RPC).
5. **Training** = plain fine-tune on merged/correction datasets via the current `POLICY_REGISTRY` + fusion pipeline (the extra column is tolerated by the v3.0 format [RI]).

**Policy-action flushing on takeover [AR]:** for ACT/Diffusion the queue is capacity 2 / preload 1 / age 0.25 s, so helper termination (`_cancel_current` kills the process tree) + sequence rejection suffices; for VLA chunk mode (capacity 64 when later enabled) the queue **MUST** be flushed and the helper hard-terminated **before** ownership transfer — make termination-then-reject the documented contract.

**Dataset compatibility:** normal LeRobot datasets store the column (upstream dagger proves the pattern at 0.6.0 [VF-up]); TeLeRobot quick/deep validation and fusion must be re-checked to tolerate the extra column (they validate task refs + structure, not column absence [RI]) — add a fixture test.

**Explicitly DO NOT build yet [AR]:** online RL/HIL-SERL-style updates; automatic policy resume; DAgger-weighted loss training (upstream ships none); foot-pedal input; per-frame camera-source timestamps (consistent with the existing documented stance, README :471–472); a second arbitration/estop layer (existing ownership + 0.3 s staleness + fail-closed queue are sufficient).

**Required new safety validation [AR]:** takeover-latency test (max one in-flight policy action at 30 Hz), rearm-after-takeover neutrality, recording-during-policy episode-discard paths, dataset `intervention` round-trip through validation + fusion + training.

**Complexity: Medium. Risk: Medium. Hardware validation is mandatory before any enabled release.**

---

## 5. Phone teleoperation

**Upstream state [VF-up]:** released module `src/lerobot/teleoperators/phone/` since v0.4.0 (PR #1681, merged 2025-09-18; present at tag v0.6.0 [https://api.github.com/repos/huggingface/lerobot/contents/src/lerobot/teleoperators/phone?ref=v0.6.0]). The `[phone]` extra = `hebi-py>=2.8,<2.12` + `teleop>=0.1,<0.2` + fastapi + scipy. **iOS** = the third-party HEBI Mobile I/O app streaming ARKit 6-DoF pose over LAN (HEBI SDK discovery; NOT WebXR) + 8 analog / 8 digital inputs. **Android** = **WebXR in the phone browser** via the `teleop` PyPI lib (https://github.com/SpesRobotics/teleop): the PC serves a local HTTPS page (FastAPI), the user accepts a self-signed cert, and the browser streams device pose (4×4 matrix) + touch/button messages. Commands Cartesian EE through the SAME `EEReferenceAndDelta→EEBoundsAndSafety→GripperVelocityToJoint→InverseKinematicsEEToJoints` chain (`MapPhoneActionToRobotAction`); calibration = hold phone screen-up, top edge = robot forward, capture reference (hold B1 on iOS / press Move on Android), reference re-captured on every re-enable; the `phone_to_so100` examples run at 30 FPS through the exact `record_loop` of `lerobot-record` → datasets with absolute EE observations/actions (`action.ee.*`, `observation.state.ee.*` extra keys); SO-101 supported via the SO-ARM101 URDF + docs statement. **No CLI wiring** — `make_teleoperator` lacks the phone pipeline; the documented path is example scripts → maturity = released but example-level; no official latency numbers and no network watchdog documented [UV].

**Why NOT the upstream module as-is [AR + VF-code]:** it wants to own the robot connection **in-process** — duplicating TeLeRobot's centralized ownership / staleness / rearm / 30 Hz / recording / safety and breaking the backend-owns-robot invariant: `.agents/AGENTS.md` :22–23 states *"The backend owns the robot connection. Inference helpers must not open a second robot connection."* and `README.md` :315–317 states that *"camera and robot adapters are owned by the backend, not by the browser"* [VF-code]. (The stronger gloss "the browser and every input device are clients only" is our [AR] paraphrase of those rules, not a quoted sentence.)

**Recommended integration [AR]:** phone = **another FramePacket client**. Android-first: extend the `web_ui` hosting (:8765 HTTPS — `webxr_server.py` :117 with ssl context, served on 0.0.0.0; cert-accept flow already documented for new devices) with a non-XR or WebXR phone page that converts the phone WebXR/DevicePose frame client-side into the SAME XR-frame quaternion convention the A-Frame controllers emit; map one screen-hold = grip(`enabled`), a slider/button = trigger(gripper), a second axis = `joystickX`(wrist roll), and emit FramePackets at ≥10 Hz to :8080. **Backend changes: NONE for control** — ownership / staleness / rearm / IK / recording are all reused; phone-vs-VR simultaneity is already prevented by single-owner arbitration (§1.4), so ROADMAP's stated requirement is pre-satisfied. Required prerequisites from §3: **H4** (trigger-neutral rearm), **H6** (runtime-settings auth); **H5** recommended. Optional: formalize FramePacket as a documented adapter schema (Phase 0) + an optional `input_source:"vr"|"phone"` provenance field (must remain optional; not persisted in the dataset by default). **iOS: deferred** — the HEBI app dependency, or non-WebXR iOS browser limits (Safari has no WebXR); revisit if upstream or a library provides a pure-browser path [UV].

**Data flow:** phone browser (WebXR pose + touch) → wss :8080 FramePacket (neutral first) → ownership claim → staleness/rearm as-is → `MapVRActionToRobotAction` → IK chain → 30 Hz loop → episode actions unchanged.

**Tests:** protocol conformance of a synthetic phone client (reuse `tests/test_controller_input_safety.py` harness patterns), client-side convention correctness across device models, LAN latency/stall behavior at the 0.3 s boundary, UI-button trigger neutralization parity with the Quest frontend. **Hardware validation:** bench-bot per-device orientation-calibration drift, Wi-Fi tail behavior, camera video viewing on the phone (existing WebRTC path).

**Complexity: Low–Medium. Risk: Low (the control path is unchanged).**

---

## 6. LeRobot version findings — v0.6.0 pin vs v0.6.1 (do NOT upgrade in this task)

All [VF-up] from https://github.com/huggingface/lerobot/releases/tag/v0.6.1 + tag listings; `main` is 0.6.2-dev, 42 commits ahead of v0.6.1 at research time. The TeLeRobot pin is exact: `lerobot==0.6.0` (`install/requirements-wsl-lock.txt` :76) and `LEROBOT_VERSION = "0.6.0"` asserts (`launcher/optional_policy_lifecycle.py` :25, :57–58, health check `_IMPORT_CHECK` :29–37) [VF-code].

**Relevant fixes 0.6.0 → 0.6.1:** Feetech transient read retries #4207 (SO leader/follower) and #4126 (motor-range recording); P coefficient configurable #4142; None-observation guard #4255; BiSO config mirror #4238; teleop-before-robot connect order (watchdog jump fix) #4166; rollout: policy-revision loading #4161, reject incompatible RTC policies #4228, torch-compile fix #4268, smooth_handover flags #4159/#4160, BiSO smooth handover #4028; datasets: clear video staging on episode reset #3683, **multi-dimensional per-frame `add_frame` #4246** (directly relevant to HIL custom columns), episode stats aggregation #4276, parquet column-order #3964, `--dataset.no_stamp` #4190, private-dataset token arg #4136; **rotation: reject zero-norm/invalid quaternions #3988** (affects teleop quaternion paths). **BREAKING:** #4232 `lerobot.types` → `lerobot.lerobot_types` — audit TeLeRobot imports before any bump. No phone-teleoperator fixes in the window.

**Main-only (post-0.6.1, NOT usable at the pin):** LanceDB storage backend #4363, reader registry #4541, faster delta queries #4314, HIL-SERL reset-config fix #4545, Foxglove Lance playback #4542.

**Recommendation [AR, no action now]:** a planned 0.6.0→0.6.1 lock bump is cheap insurance **before shipping HIL** (quaternion validation #3988 + Feetech retries #4207/#4126 + multi-dim `add_frame` #4246 touch exactly those paths); re-verify the `lerobot.types` rename audit and the lock regeneration procedure at that time. Everything else in this handoff is verified present **AT** the v0.6.0 tag.

---

## 7. Recommended implementation sequence

**Strategic direction (policy statements to honor):**
(a) **NO** model-comparison/evaluation feature;
(b) models with credible SO-101 evidence become **optional downloadable models** where technically and licensing-wise possible — SmolVLA first (env already exists and is cheapest), MolmoAct2 next (zero-shot differentiator), pi05 only for ≥24 GB GPU users, GR00T **blocked-by-default pending license-acceptance UX**, OpenVLA-OFT / Multitask-DiT / Ernie-VLA excluded;
(c) **NO** giant plugin framework — `POLICY_REGISTRY` + `OptionalPolicyTarget` already ARE the plugin surface [VF-code];
(d) reuse LeRobot everywhere (already true for training/IK chain/dataset/fusion — keep wrapping, do not fork upstream behavior);
(e) every change to physical control = small, separately testable, reversible (H1–H9 ship as independent, individually revertable commits behind tests);
(f) HIL reuses existing ownership/safety machinery (no second arbiter);
(g) phone reuses the existing controller path (no new backend subsystem);
(h) Isaac never becomes a dependency to replace existing IK.

**Phases:**
- **Phase 0 — hygiene:** document the FramePacket as the official input-adapter contract (§1.4); audit-only planning for the 0.6.1 bump (§6); reconcile Poetry-vs-lock divergence — `poetry.lock` carries torch 2.7.1 (:4759/:4760 region) and transformers 5.5.4 (:4924 region) for dev, while the install paths use `install/requirements-wsl-lock.txt` **only** (torch 2.10.0 :157, transformers 5.4.0 :158) [VF-code]; fix the dead `5:1` scale (H9), the misleading ~30 Hz comment (H8), and dead `has_initial_position` (H8).
- **Phase 1 — teleop hardening package H1–H9** (mostly no-robot; bench-bot at end).
- **Phase 2 — rollout recording** (autonomous-only first), then manual Quest HIL takeover (§4) — P1 strategic value: the data flywheel.
- **Phase 3 (hardware-gated, parallel) — SmolVLA rollout validation** → flip `rollout_supported`.
- **Phase 4 — Android phone client** (§5), after H4/H6 land.
- **Phase 5 — MolmoAct2 DLC** (after §2 blockers resolve: `--rename_map` wiring, joint-frame calibration check, license disclosure).
- **Wait-for-hardware/Linux:** all VLA chunk rollout, native-Linux acceptance, Wi-Fi tail behavior.
- **Reject unless upstream improves:** Isaac Teleop dependency, GR00T-by-default (license), Multitask DiT, OpenVLA-OFT, Ernie-VLA, automatic resume, online policy updates, foot-pedal HIL.

---

## Appendix A — Open questions requiring hardware validation

1. Does `raise_on_jump` actually fire on real glitches in TeLeRobot's chain (i.e. is H1's failure mode real on hardware)? [RI pending]
2. placo solve latency near singularities (H3 threshold calibration).
3. End-to-end Quest→motor latency (no published numbers exist for any SO-101 stack [UV]).
4. Gripper state at rearm — does the H4 snap actually occur with the Quest frontend?
5. Takeover latency ≤ 1 in-flight policy action at 30 Hz (§4 safety validation).
6. VLA chunk timing at 30 Hz — the gate condition for flipping `rollout_supported` (§1.3, §2).
7. Sag/re-latching behavior — does arm sag between grip cycles cause reference drift (H7)?
8. Feetech transient retries (#4207) under HIL load — do dropouts show up at takeover boundaries (§6)?
9. Native-Linux acceptance of the whole teleop+policy stack (`docs/LINUX_PORTABILITY_AUDIT.md` context [VF-code]).
10. Phone Wi-Fi tail behavior at the 0.3 s staleness boundary (§5).

## Appendix B — Primary-source link register (flat)

- https://huggingface.co/docs/lerobot/il_robots
- https://github.com/huggingface/lerobot/tree/main/src/lerobot/policies/act
- https://github.com/huggingface/lerobot/tree/main/src/lerobot/policies/diffusion
- https://huggingface.co/lerobot/smolvla_base
- https://huggingface.co/blog/smolvla
- https://huggingface.co/docs/lerobot/smolvla
- https://huggingface.co/api/models/lerobot/smolvla_base/tree/main
- https://huggingface.co/lerobot/pi0_base
- https://huggingface.co/docs/lerobot/pi0
- https://github.com/Physical-Intelligence/openpi
- https://raw.githubusercontent.com/Physical-Intelligence/openpi/main/LICENSE_GEMMA.txt
- https://huggingface.co/lerobot/pi05_base
- https://huggingface.co/docs/lerobot/pi05
- https://arxiv.org/abs/2606.08881
- https://api.github.com/repos/huggingface/lerobot/contents/src/lerobot/policies/molmoact2?ref=v0.6.0
- https://huggingface.co/docs/lerobot/molmoact2
- https://huggingface.co/lerobot/MolmoAct2-SO100_101-LeRobot
- https://github.com/allenai/molmoact2
- https://huggingface.co/blog/lerobot-release-v060
- https://huggingface.co/docs/lerobot/multi_task_dit
- https://huggingface.co/nvidia/GR00T-N1.7-3B/raw/main/LICENSE
- https://huggingface.co/blog/nvidia/nvidia-isaac-teleop-and-gr00t17-in-lerobot
- https://github.com/moojink/openvla-oft/issues/152
- https://github.com/huggingface/leLab
- https://github.com/huggingface/lerobot/tree/v0.6.0/examples/isaac_teleop_to_so101
- https://raw.githubusercontent.com/huggingface/lerobot/main/examples/isaac_teleop_to_so101/common.py
- https://nvidia.github.io/IsaacTeleop/main/references/retargeting/so101.html
- https://raw.githubusercontent.com/huggingface/lerobot/v0.6.0/src/lerobot/robots/so_follower/robot_kinematic_processor.py
- https://github.com/kabilankb/SO-101-VR-Control
- https://api.github.com/repos/huggingface/lerobot/tree/v0.6.0/src/lerobot/strategies (actual path: `src/lerobot/rollout/strategies`)
- https://raw.githubusercontent.com/huggingface/lerobot/v0.6.0/src/lerobot/rollout/strategies/dagger.py
- https://raw.githubusercontent.com/huggingface/lerobot/v0.6.0/docs/source/inference.mdx
- https://github.com/huggingface/lerobot/blob/main/docs/source/hil_data_collection.mdx
- https://github.com/huggingface/lerobot/blob/v0.6.1/docs/source/hilserl.mdx
- https://github.com/huggingface/lerobot/releases/tag/v0.6.1
- https://api.github.com/repos/huggingface/lerobot/contents/src/lerobot/teleoperators/phone?ref=v0.6.0
- https://github.com/SpesRobotics/teleop
- https://nvidia.github.io/IsaacTeleop/main/getting_started/lerobot/data_collection_sim.html

---

*This document was produced by an orchestrated read-only investigation on 2026-09-02; no code was executed and no behavior was changed.*
