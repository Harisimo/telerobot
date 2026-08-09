# Pre-Linux Slimming and Simplification Recommendations

This document records the read-only audit of the current TeLeRobot program and the recommended cleanup work to complete before moving to a Linux-native version.

The recommendations are ordered primarily by the amount of redundant code or runtime weight they can remove, with low-risk changes first. “Code volume” refers to likely removable or movable source/declaration volume, not an exact promise of line-count reduction. Moving code into modules improves maintainability and reduces the size of individual files, but does not reduce total repository lines by itself.

## Scope and constraints

The following must remain protected throughout the cleanup:

- LeRobot integration and its expected APIs.
- Dataset, checkpoint, calibration, and training-resume compatibility.
- Windows operation until the Linux-native replacement is proven.
- Native Linux/V4L2 camera support and future multi-camera support.
- Persistent camera roles and camera configuration.
- WebXR teleoperation and episode save/discard/finalize workflows.
- Browser dashboard workflows needed by the future phone and Lite versions.
- Backend ownership, safety interlocks, policy behavior, localhost transport, and redaction rules.
- Support for the current multi-camera design, including the roadmap target of up to eight cameras.
- URDF and mesh assets until the kinematics and simulation paths have been validated against replacements.

The safest order is to remove duplication and unused scaffolding first, then optimize hot paths, and only later consider protocol or process-topology changes.

## Ranked recommendations

| Code volume | Removal severity | Recommendation | Expected effect | Required guardrail |
|---|---|---|---|---|
| Very large in the default installation; medium in total repository lines | Low | Separate optional diagnostics, benchmarking, and developer tooling from the normal runtime | Shrinks the default program and installation without deleting capabilities. Candidate tools include camera benchmarking, deep dataset audits, notebook support, and training-preparation utilities. | Keep the tools available as explicit commands or optional dependency groups. Do not remove the operational dataset, training, or policy workflows. |
| Large | Low | Remove thin launcher wrappers left after Phase 1 extraction | Deletes forwarding functions, compatibility wrappers, and duplicated argument plumbing in the monolithic launcher. | Update all callers and tests first. Preserve the helper’s public behavior where it is still used by another component. |
| Large in file size; small to medium in total lines | Low | Split `launcher/launcher.py` and `src/telerobot/cli.py` into focused modules | Makes the program easier to reason about and reduces the size of the main files. Likely boundaries are camera lifecycle, WSL/USBIP, dataset workflows, training/policy workflows, supervisor API, UI state, and teleoperation. | Treat this primarily as an ownership refactor. Do not change command behavior or remove functionality merely because code moved. |
| Medium | Low | Consolidate the two camera-reader implementations behind one shared interface | The native/MJPEG reader and URL camera reader duplicate methods for latest frames, frame IDs, waiting for new frames, FPS, and release. A shared base/protocol and common frame-state helper can remove repeated code. | Keep separate Windows bridge/MJPEG and native Linux/V4L2 acquisition backends. Preserve frame IDs, latest-frame semantics, timeouts, and release behavior. |
| Medium | Low | Share OpenCV capture compatibility and unavailable-capture handling | The Windows camera bridge and snapshot utility contain overlapping capture fallback and unavailable-device behavior. | Preserve the different process lifecycles and command-line behavior. Only share the common compatibility layer. |
| Medium | Low | Consolidate repeated backend helper-client code | Reset, dataset-pose, backend-state, and policy helper scripts repeat WebSocket connection, SSL-context, timeout, JSON, and error-handling patterns. | Keep each command’s protocol and security behavior unchanged. Centralize transport mechanics, not command semantics. |
| Medium | Low | Create one shared implementation for local-IP discovery and SSL context creation | `webxr_server.py` and `websocket_server.py` duplicate server setup helpers. | Preserve certificates, localhost transport, browser compatibility, and redaction behavior. |
| Medium | Low | Unify option and settings declarations used by the desktop and browser interfaces | Shared definitions for camera roles, robot selection, recording options, policy options, and runtime controls can remove duplicated labels, defaults, and validation. | Share schema and validation only. Keep desktop and browser presentation layers independent until the browser replacement is proven. |
| Medium | Low to medium | Replace duplicate runtime settings paths with one authoritative state model | The control loop currently combines periodic runtime-file checks with WebSocket-applied settings and writes state back to disk. This creates repeated parsing, validation, and synchronization logic. | Keep the file format and WebSocket fields backward compatible. Treat file polling as a compatibility adapter during the migration. |
| Small to medium | Low | Make heavy imports lazy | `config.py`, `cli.py`, and server package initialization eagerly load LeRobot, camera, WebXR, WebSocket, NumPy, OpenCV, and related modules even for lightweight commands such as help or limited validation. | Do not remove LeRobot or camera dependencies. Lazy-load them at the command or feature boundary so Linux, training, policy, and calibration paths still work. |
| Small to medium | Low | Separate runtime, training/policy, hardware, and developer dependency groups | The WSL lock contains the complete training and policy stack, while the project also declares development-only packages. Direct import inspection found no main-runtime imports for `matplotlib`, `ipykernel`, `hebi-py`, `teleop`, or the third-party `asyncio` package. | Move candidates to optional groups only after clean-install validation. Keep LeRobot and its actual transitive requirements intact. Do not infer safety from the absence of a direct import alone. |
| Small to medium | Low | Remove the third-party `asyncio` declaration if confirmed unnecessary | `asyncio` is provided by Python’s standard library and is used as a standard-library module. | Validate all supported Python versions and clean environments before removing the declaration. |
| Small to medium | Low | Remove obsolete imports and stale post-extraction terminology | The repository still contains imports, names, comments, and compatibility terminology left from earlier architecture stages. | Remove only items confirmed unused by repository-wide reference search and command-level tests. |
| Small to medium | Low | Delete dead callbacks, unused UI state, and unreachable branches | The launcher and browser dashboard retain state handlers and callback paths that appear to be no longer connected after workflow extraction. | Verify event wiring for desktop, browser, WebXR, phone-sized layouts, and fallback flows before deletion. |
| Small to medium | Low | Stop writing runtime fields that are no longer consumed | `TeleopConfig.speed` and `TeleopConfig.smoothing` appear to be parsed or stored without affecting the current controller path. `CameraConfig.warmup_s` is retained for compatibility but is not used by the current manual camera path. | Continue reading old configuration fields where compatibility requires it. Remove fields from the active schema only after the Linux configuration contract is defined. |
| Small to medium | Low to medium | Replace repeated string-based camera-role and dataset-key logic with typed constants or maps | Camera role keys, friendly-name cleanup, dataset path keys, and option labels are repeated in several areas. | Preserve existing persisted role names, dataset keys, and configuration file formats. Add migration aliases where necessary. |
| Small to medium | Low to medium | Cache static camera configuration and capability data | Camera sets, role mappings, and camera metadata are repeatedly rebuilt or normalized during launcher and runtime operations. | Invalidate caches on camera configuration changes, device reconnects, and role changes. Do not cache live frames or device state incorrectly. |
| Small to medium | Medium | Cache dataset feature projections and frame schema | `build_dataset_frame` performs repeated feature iteration and creates arrays on every recorded frame. A cached schema/projection can reduce Python work and temporary allocations. | Preserve feature names, shapes, dtypes, ordering, timestamps, episode layout, and LeRobot dataset compatibility. |
| Small to medium | Medium | Gate or reduce diagnostic work in the control loop | Per-frame camera FPS estimation, checksums, timing bookkeeping, and repeated diagnostic calculations add work even when detailed diagnostics are not requested. | Keep safety-relevant monitoring active. Make nonessential checks configurable and retain periodic health reporting. |
| Medium runtime efficiency; small source reduction | Medium | Reduce unnecessary camera-frame copies and color conversions | The current path converts RGB to BGR in the CLI and then converts BGR back to RGB in the WebXR stream path. This can create a full-frame copy and conversion per camera frame. | Establish one explicit internal pixel-format contract. Validate WebXR, browser streaming, recording, policy observations, and native Linux camera frames before changing it. |
| Medium runtime efficiency; small source reduction | Medium | Reuse or pool camera-frame buffers where safe | `CameraStreamTrack.update_frame` and `recv` repeatedly allocate or wrap frame data. Reusing buffers can reduce allocation pressure at camera rates. | Preserve frame ownership and thread safety. Never reuse a buffer while an encoder, recorder, or consumer may still read it. |
| Medium runtime efficiency; small source reduction | Medium to high | Add internal observation caching for policy requests | The policy WebSocket path repeatedly reads, copies, JPEG-encodes, Base64-encodes, and JSON-serializes camera observations. A short-lived cache keyed by frame ID can prevent repeated work when consumers request the same frame. | Preserve the existing WebSocket message schema and policy behavior first. Do not change backend ownership or safety interlocks before phone and Lite workflows are validated. |
| Small to medium | Medium | Consolidate repeated JSON and serialization helpers | Camera, runtime settings, policy, and status messages each contain repeated conversion and validation patterns. | Keep wire formats stable for the browser, WebXR, policy tools, and future Android/phone clients. |
| Medium | Medium | Simplify controller compatibility branches after the supported hardware matrix is explicit | The controller contains unified and legacy dual-arm paths with overlapping behavior. | Keep branches needed for supported robot variants. Remove only paths that are formally out of support and covered by hardware tests. |
| Small to medium | Medium | Remove old LeRobot import/API compatibility branches after the 0.6 support policy is finalized | Compatibility imports exist in VR processing, kinematics, dataset constants, and episode cancellation behavior. | This is a possible cleanup after the LeRobot 0.6 migration is stable. Keep data/checkpoint/calibration/training-resume compatibility even if old Python API shims are removed. |
| Medium to large | Medium to high | Merge or redesign Windows camera bridge processes | The launcher starts one camera bridge process per selected Windows camera, each with its own OpenCV and HTTP server. A shared process could reduce duplicated setup and process overhead. | Defer until the Linux camera adapter and multi-camera bandwidth model are established. Preserve independent failure/restart behavior, camera roles, and up-to-eight-camera support. |
| Large | High | Replace the current WebSocket/HTTP policy transport or merge server responsibilities | This could reduce server code, but it changes protocol ownership and integration boundaries. | Do not do this as routine slimming. First freeze protocol contracts and validate desktop, WebXR, browser, phone, Lite, and policy clients. |
| Large | High | Merge WebXR and browser/WebSocket server implementations | The servers share some helpers but have different responsibilities and client contracts. | Share small infrastructure helpers only. Keep protocol-specific servers separate until all future clients have passed regression testing. |
| Large | High | Remove the desktop launcher | The desktop launcher currently owns hardware setup, WSL, USBIP, camera bridges, calibration, dataset workflows, training, policy, and fallback controls. | Keep it until the Linux-native backend and browser/Lite workflows fully replace its operational coverage. |
| Large | High | Remove or substantially reduce the WebXR interface | WebXR is a current teleoperation and episode-management path and is part of the future phone/Lite foundation. | Do not remove it before an equivalent validated client exists and the backend safety/recording behavior is preserved. |
| Very large binary and asset volume | High | Delete or simplify URDF and STL simulation assets | The tracked robot description and mesh assets occupy significant repository volume, but they are referenced by kinematics/simulation paths. | Do not remove them before checking all URDF references, mesh loading, calibration, visualization, and future Linux simulation requirements. |
| Large | High | Remove native Linux/V4L2 camera paths because Windows bridges are simpler | This would reduce current code but directly conflicts with the Linux-native roadmap. | Never remove these paths. They are a foundational dependency of the planned Linux version. |
| Large | High | Remove multi-camera, persistent role, or camera-layout support | This would reduce code but would break current and planned workflows. | Never remove these capabilities. The roadmap explicitly preserves role persistence and multi-camera operation. |
| Large | High | Remove LeRobot integration or replace it with a local abstraction that hides it | This might reduce visible integration code but would undermine the current data, robot, policy, and training foundation. | Keep LeRobot as a foundational dependency. Simplify the surrounding adapter boundaries instead. |

## Dependency-specific recommendations

The dependency audit covered declarations and repository imports rather than assuming that every declared package is required by the main teleoperation command.

### Keep as foundational

- `lerobot`: core robot, dataset, camera, training, and policy integration.
- `numpy`: frame, kinematics, controller, and dataset operations.
- OpenCV: Windows camera capture, image conversion, JPEG encoding, and camera utilities.
- `websockets`: runtime control and backend communication.
- `aiohttp`, `aiohttp-cors`, `aiortc`, and `av`: browser/WebRTC and server paths where currently used.
- Servo and kinematics dependencies required by the supported hardware matrix.
- Dependencies required by the WSL training and policy environment, unless the corresponding feature is intentionally moved to an optional installation profile.

### Candidates for optional groups or removal from the default runtime

- `matplotlib`: appears to be tooling/visualization-oriented rather than a main runtime dependency.
- `ipykernel`: notebook/developer support.
- `hebi-py`: hardware-specific support if HEBI hardware is not part of the supported baseline.
- `teleop`: retain only if a current supported path imports it at runtime.
- Third-party `asyncio`: standard-library functionality should not require a package declaration.
- Camera benchmarking and deep dataset-audit tools: keep available, but do not force them into the normal operational environment.

These are not automatic deletion decisions. A package should be removed from a default group only after:

1. Direct and dynamic imports have been checked.
2. LeRobot’s transitive requirements have been considered.
3. A clean installation has been tested.
4. Teleoperation, cameras, recording, WebXR, dashboard, policy, calibration, and training commands have been smoke-tested as applicable.
5. The optional installation path has been documented.

## Recommended pre-Linux implementation order

### Do before the Linux-native transition

1. Remove confirmed dead wrappers, imports, callbacks, and unreachable branches.
2. Separate optional diagnostics, benchmarking, notebook, and developer dependencies.
3. Lazy-load heavy feature dependencies.
4. Centralize shared camera-reader, capture-compatibility, SSL, local-IP, and helper-client code.
5. Unify settings schemas while retaining existing file and WebSocket formats.
6. Reduce duplicated runtime-state ownership.
7. Cache dataset schema/projections and gate nonessential diagnostics.
8. Remove unnecessary frame conversions and allocations after establishing a tested pixel-format contract.
9. Document and test the supported LeRobot and hardware compatibility matrix.
10. Keep each cleanup in a small, reversible checkpoint with regression tests.

### Defer until after Linux and future-client contracts are proven

- Merging camera bridge processes.
- Replacing or redesigning WebSocket/HTTP protocols.
- Merging WebXR and browser server responsibilities.
- Removing the desktop launcher.
- Removing WebXR or browser workflows.
- Removing V4L2/Linux camera paths.
- Reducing multi-camera or persistent camera-role support.
- Removing URDF/STL assets.
- Removing LeRobot integration.
- Removing data, checkpoint, calibration, or training-resume compatibility.

## Expected line-count impact

The largest direct source reductions should come from:

- deleting thin wrappers and stale compatibility scaffolding;
- consolidating duplicated camera-reader methods;
- sharing repeated helper-client and server setup code;
- removing duplicate settings/option declarations;
- deleting dead callbacks and unused state;
- removing unused dependency declarations and associated import paths.

Splitting the large launcher and CLI files will substantially improve maintainability, but it will not reduce total lines unless the split also exposes and removes duplication. Optional tools moved to separate installation groups reduce the default shipped program more than the total repository line count.

## Completeness and audit limitations

The inspection covered the tracked Python, JavaScript, HTML, CSS, PowerShell, batch, TOML, YAML, Markdown, and simulation-asset references in the repository. It included:

- dependency declarations and direct imports;
- command entry points and launcher references;
- server/client boundaries;
- camera, WebXR, policy, dataset, calibration, training, and simulation paths;
- stale compatibility branches and post-extraction wrappers;
- optional tools and likely dead declarations;
- roadmap requirements affecting Windows, Linux/V4L2, browser, phone, Lite, LeRobot, and multi-camera support.

This is a complete static cleanup inventory to the level that can be established without changing or running the program. It cannot prove every runtime-only or hardware-specific possibility. The remaining validation work requires clean-install tests, Windows/WSL execution, camera hardware, robot hardware or simulators, browser/WebXR clients, policy rollouts, and eventually Linux/V4L2 testing.

No program files were changed as part of this audit.
