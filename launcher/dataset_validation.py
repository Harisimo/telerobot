"""Pure parsing and presentation helpers for launcher dataset validation."""


def extract_marked_text(text, start_marker, end_marker):
    """Return stripped text between the first complete pair of markers."""
    start = text.find(start_marker)
    end = text.find(end_marker)
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start + len(start_marker) : end].strip()


def format_task_instruction_display(value):
    """Return the 📝 Task display line for a stored instruction.

    Whitespace is collapsed; instructions longer than ten words are limited
    to the first ten with an ellipsis. Missing values render as "not found".
    The stored instruction itself is never modified.
    """
    task = " ".join(str(value or "").split())
    words = task.split()
    if len(words) > 10:
        task = " ".join(words[:10]) + "..."
    return f"📝 Task: {task or 'not found'}"


def _format_task_instruction_details(value):
    """Format the stored task without shortening it for the details panel."""
    task = " ".join(str(value or "").split())
    return f"📝 Task: {task or 'not found'}"


def _humanize_joint_name(value):
    """Return a short, operator-friendly joint label for structured details."""
    name = str(value or "").replace(".pos", "").replace("_", " ")
    return " ".join(name.split()).title() or "Joint"


def _fusion_source_episode_count(source):
    """Read the contributed count from current and legacy fusion manifests."""
    if not isinstance(source, dict):
        return None
    for key in (
        "included_episodes", "contributed_episodes", "selected_episodes",
        "episode_count", "episodes", "count",
    ):
        value = source.get(key)
        if isinstance(value, bool):
            continue
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count >= 0:
            return count
    indices = source.get("selected_episode_indices")
    if isinstance(indices, list):
        return len(indices)
    return None


def build_validation_details(data, audit_report=None):
    """Build structured evidence for the dashboard's expandable details view.

    The text summaries remain available for logs and API compatibility.  This
    model keeps the browser from having to parse those presentation strings,
    while retaining every task sentence and camera metric.
    """
    source = data if isinstance(data, dict) else dict(data or {})
    audit = audit_report if isinstance(audit_report, dict) else dict(audit_report or {})
    ds_info = source.get("dataset_info") or {}
    if not isinstance(ds_info, dict):
        ds_info = {}
    metadata = ds_info.get("info") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    features = ds_info.get("features") or {}
    if not isinstance(features, dict):
        features = {}

    def first_value(*values):
        return next((value for value in values if value is not None), None)

    action_shape = features.get("action", {}).get("shape", [])
    state_shape = features.get("observation.state", {}).get("shape", [])
    cameras = source.get("cameras") or [
        {"key": key.removeprefix("observation.images.")}
        for key in features
        if key.startswith("observation.images.")
    ]
    camera_names = [
        str(camera.get("key", camera.get("name", "?")))
        for camera in cameras
        if isinstance(camera, dict)
    ]
    overview_values = [
        ("Episodes", first_value(source.get("episodes_total"), ds_info.get("num_episodes"))),
        ("Frames", first_value(source.get("total_frames"), ds_info.get("num_frames"), metadata.get("total_frames"))),
        ("FPS", first_value(source.get("fps"), metadata.get("fps"))),
        ("Action dimensions", first_value(source.get("action_dim"), action_shape[0] if action_shape else None)),
        ("State dimensions", first_value(source.get("state_dim"), state_shape[0] if state_shape else None)),
        ("Cameras", ", ".join(camera_names) if camera_names else None),
    ]
    passed = source.get("passed")
    if passed is not None:
        overview_values.append(("Status", "PASS" if passed else "FAIL"))
    overview = [{"label": label, "value": value} for label, value in overview_values if value is not None]

    tasks = source.get("tasks") or ds_info.get("tasks") or []
    tasks = [str(task) for task in tasks if str(task).strip()]
    task_instruction = source.get("task_instruction")
    if not tasks and task_instruction:
        tasks = [str(task_instruction)]

    pose_source = source.get("inference_start_pose") or audit.get("inference_start_pose") or {}
    pose_names = pose_source.get("joint_names") or []
    pose_target = pose_source.get("target") or []
    starting_pose = []
    for name, value in zip(pose_names, pose_target):
        try:
            formatted = f"{float(value):.2f}"
        except (TypeError, ValueError):
            formatted = str(value)
        starting_pose.append({"label": _humanize_joint_name(name), "value": formatted})

    cadence = source.get("camera_cadence") or audit.get("camera_cadence") or {}
    if not isinstance(cadence, dict):
        cadence = {}
    camera_evidence = []
    for camera_name, metric in (cadence.get("cameras") or {}).items():
        if not isinstance(metric, dict):
            continue
        camera_evidence.append({
            "name": str(camera_name),
            "decoded_distinct_fps": metric.get("decoded_distinct_fps"),
            "decoded_distinct_fps_basis": metric.get(
                "decoded_distinct_fps_basis",
                "post_encoding_decoded_visual_identity",
            ),
            "exact_adjacent_duplicate_percentage": metric.get("exact_adjacent_duplicate_percentage"),
            "status": metric.get("status"),
        })
    camera_summary = {
        "average_decoded_distinct_fps": cadence.get("average_decoded_distinct_fps"),
        "average_exact_adjacent_duplicate_percentage": cadence.get("average_exact_adjacent_duplicate_percentage"),
        "source_freshness": cadence.get("source_freshness"),
        "source_freshness_unavailable_reason": cadence.get("source_freshness_unavailable_reason"),
        "decoded_distinct_fps_basis": cadence.get(
            "decoded_distinct_fps_basis",
            "post_encoding_decoded_visual_identity",
        ),
        "status": cadence.get("status"),
    }
    camera_summary = {key: value for key, value in camera_summary.items() if value is not None}

    fusion = source.get("fusion") or {}
    fusion_details = None
    if isinstance(fusion, dict) and fusion.get("type") == "telerobot_dataset_fusion":
        fusion_details = {
            "sources": [
                {
                    "name": item.get("name", "?"),
                    "included_episodes": _fusion_source_episode_count(item),
                }
                for item in fusion.get("sources", [])
                if isinstance(item, dict)
            ],
            "mode": fusion.get("mode"),
        }
    return {
        "overview": overview,
        "tasks": tasks,
        "starting_pose": starting_pose,
        "camera_evidence": camera_evidence,
        "camera_summary": camera_summary,
        "fusion": fusion_details,
        "issues": [str(issue) for issue in source.get("issues", [])],
    }


def summarize_dataset_validation(quick_summary, audit_report):
    """Combine automatic metadata and motion checks into one result."""
    cameras = quick_summary.get("cameras", [])
    camera_names = ", ".join(camera.get("key", "?") for camera in cameras)
    finite_failures = audit_report.get("finite_failures", 0)
    passed = bool(quick_summary.get("passed")) and finite_failures == 0
    lines = [
        f"📦 Episodes: {quick_summary.get('episodes_total', '?')}",
        f"🎞️ Frames: {quick_summary.get('total_frames', '?')}",
        f"⏱️ FPS: {quick_summary.get('fps', '?')}",
        (
            f"🦾 Action / state dimensions: {quick_summary.get('action_dim', '?')} / "
            f"{quick_summary.get('state_dim', '?')}"
        ),
        f"📷 Cameras: {camera_names or 'none'}",
    ]
    tasks = quick_summary.get("tasks") or []
    if len(tasks) > 1:
        lines.append("📝 Tasks: " + "; ".join(str(task) for task in tasks))
        lines.append("⚠️ ACT/Diffusion advisory: mixed tasks may be ambiguous without language conditioning.")
    fusion = quick_summary.get("fusion") or {}
    if isinstance(fusion, dict) and fusion.get("type") == "telerobot_dataset_fusion":
        lines.append("🔗 Type: Fused Dataset")
        sources = fusion.get("sources") or []
        if sources:
            lines.append("   Fused from: " + ", ".join(str(item.get("name", "?")) for item in sources if isinstance(item, dict)))
    start_pose = audit_report.get("inference_start_pose") or {}
    names = start_pose.get("joint_names") or []
    target = start_pose.get("target") or []
    if len(names) == len(target) == 6:
        pose = ", ".join(
            f"{name.replace('.pos', '')}={float(value):.2f}"
            for name, value in zip(names, target)
        )
        lines.append(f"🎯 Dataset-Derived Starting Pose: {pose}")
    if len(tasks) <= 1:
        lines.append(_format_task_instruction_details(quick_summary.get("task_instruction")))
    return "\n".join(lines) + "\n"


def format_deep_dataset_summary(data):
    """Format the Dataset Summary label from a native deep-validation report."""
    lines = []
    ds_info = data.get("dataset_info", {})
    metadata = ds_info.get("info", {})

    episodes = ds_info.get("num_episodes")
    if episodes is not None:
        lines.append(f"📦 Episodes: {episodes}")

    frames = ds_info.get("num_frames")
    if frames is not None:
        lines.append(f"🎞️ Frames: {frames}")

    fps = metadata.get("fps")
    if fps is not None:
        lines.append(f"⏱️ FPS: {fps}")

    action_shape = ds_info.get("features", {}).get("action", {}).get("shape")
    if action_shape:
        lines.append(f"🦾 Action dim: {action_shape[0]}")

    state_shape = (
        ds_info.get("features", {}).get("observation.state", {}).get("shape")
    )
    if state_shape:
        lines.append(f"🦾 State dim: {state_shape[0]}")

    features = ds_info.get("features", {})
    cameras = [
        key.replace("observation.images.", "")
        for key in features
        if key.startswith("observation.images.")
    ]
    if cameras:
        lines.append(f"📷 Cameras: {', '.join(cameras)}")

    tasks = data.get("tasks") or ds_info.get("tasks") or []
    if len(tasks) > 1:
        lines.append("📝 Tasks: " + "; ".join(str(task) for task in tasks))
        lines.append("⚠️ ACT/Diffusion advisory: mixed tasks may be ambiguous without language conditioning.")
    elif len(tasks) == 1:
        lines.append(_format_task_instruction_details(tasks[0]))
    elif data.get("task_instruction"):
        lines.append(_format_task_instruction_details(data.get("task_instruction")))
    fusion = data.get("fusion") or {}
    if isinstance(fusion, dict) and fusion.get("type") == "telerobot_dataset_fusion":
        lines.append("🔗 Type: Fused Dataset")
        sources = fusion.get("sources") or []
        if sources:
            lines.append("   Fused from: " + ", ".join(str(item.get("name", "?")) for item in sources if isinstance(item, dict)))

    start_pose = data.get("inference_start_pose") or {}
    names = start_pose.get("joint_names") or []
    target = start_pose.get("target") or []
    if len(names) == len(target) == 6:
        pose = ", ".join(
            f"{name.replace('.pos', '')}={float(value):.2f}"
            for name, value in zip(names, target)
        )
        lines.append(f"🎯 Dataset-Derived Starting Pose: {pose}")

    cadence = data.get("camera_cadence") or {}
    cadence_cameras = cadence.get("cameras") or {}
    for camera_name, metric in cadence_cameras.items():
        decoded_fps = metric.get("decoded_distinct_fps")
        duplicate_pct = metric.get("exact_adjacent_duplicate_percentage")
        fps_text = (
            f"{float(decoded_fps):.2f} post-encoding decoded distinct FPS"
            if decoded_fps is not None
            else "post-encoding decoded distinct FPS unavailable"
        )
        duplicate_text = (
            f"{float(duplicate_pct):.2f}% exact adjacent duplicates"
            if duplicate_pct is not None
            else "exact duplicate percentage unavailable"
        )
        lines.append(f"📷 {camera_name}: {fps_text}; {duplicate_text}")
    if cadence.get("average_decoded_distinct_fps") is not None:
        lines.append(
            "📊 Camera average: "
            f"{float(cadence['average_decoded_distinct_fps']):.2f} post-encoding decoded distinct FPS; "
            f"{float(cadence['average_exact_adjacent_duplicate_percentage']):.2f}% exact adjacent duplicates"
        )
    if cadence_cameras:
        lines.append(
            "🔎 Source freshness: unavailable "
            f"({cadence.get('source_freshness_unavailable_reason', 'evidence unavailable')})"
        )

    passed = data.get("passed")
    status_text = "PASS" if passed else "FAIL" if passed is False else "N/A"
    lines.append(f"{'✅' if passed else '❌' if passed is False else 'ℹ️'} Status: {status_text}")
    return "\n".join(lines)


def format_quick_dataset_summary(summary):
    """Format the compact, always-visible quick-validation summary.

    Detailed evidence is kept in ``summarize_dataset_validation`` and is
    rendered only when the operator asks for more information.  Keeping this
    surface intentionally small makes a long task instruction or fused-source
    history unable to push the useful PASS result off-screen.
    """
    lines = [f"📦 Episodes: {summary.get('episodes_total', '?')}"]
    cameras = summary.get("cameras", [])
    cam_names = ", ".join(camera.get("key", "?") for camera in cameras)
    lines.append(f"📷 Cameras: {cam_names or 'none'}")
    lines.append(f"{'✅' if summary.get('passed') else '❌'} Status: {'PASS' if summary.get('passed') else 'FAIL'}")
    return "\n".join(lines)
