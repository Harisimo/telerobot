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
        lines.append(format_task_instruction_display(quick_summary.get("task_instruction")))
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
    fusion = data.get("fusion") or {}
    if isinstance(fusion, dict) and fusion.get("type") == "telerobot_dataset_fusion":
        lines.append("🔗 Type: Fused Dataset")
        sources = fusion.get("sources") or []
        if sources:
            lines.append("   Fused from: " + ", ".join(str(item.get("name", "?")) for item in sources if isinstance(item, dict)))

    cadence = data.get("camera_cadence") or {}
    cadence_cameras = cadence.get("cameras") or {}
    for camera_name, metric in cadence_cameras.items():
        decoded_fps = metric.get("decoded_distinct_fps")
        duplicate_pct = metric.get("exact_adjacent_duplicate_percentage")
        fps_text = (
            f"{float(decoded_fps):.2f} decoded distinct FPS"
            if decoded_fps is not None
            else "decoded distinct FPS unavailable"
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
            f"{float(cadence['average_decoded_distinct_fps']):.2f} decoded distinct FPS; "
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
    """Format the Dataset Summary label from a quick validation result."""
    lines = []
    lines.append(f"📦 Episodes: {summary.get('episodes_total', '?')}")
    lines.append(f"🎞️ Frames: {summary.get('total_frames', '?')}")
    lines.append(f"⏱️ FPS: {summary.get('fps', '?')}")
    lines.append(f"🦾 Action dim: {summary.get('action_dim', '?')}")
    lines.append(f"🦾 State dim: {summary.get('state_dim', '?')}")
    cameras = summary.get("cameras", [])
    if cameras:
        cam_names = ", ".join(camera["key"] for camera in cameras)
        lines.append(f"📷 Cameras: {cam_names}")
    tasks = summary.get("tasks") or []
    if len(tasks) > 1:
        lines.append("📝 Tasks: " + "; ".join(str(task) for task in tasks))
    else:
        lines.append(format_task_instruction_display(summary.get("task_instruction")))
    lines.append(f"💾 Data: {'OK' if summary.get('data_folder') else 'MISSING'}")
    lines.append(f"{'✅' if summary.get('passed') else '❌'} Status: {'PASS' if summary.get('passed') else 'FAIL'}")
    return "\n".join(lines)
