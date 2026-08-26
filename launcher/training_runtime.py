"""Pure command, report, and progress helpers for launcher training."""

import json
import re
import shlex


def build_policy_environment_command(project_wsl, venv_path, policy_type):
    """Build a no-download WSL prerequisite check for one policy."""
    return [
        "wsl.exe", f"{venv_path}/bin/python",
        f"{project_wsl}/scripts/check_policy_environment.py",
        "--policy", policy_type,
    ]


def parse_policy_environment_result(returncode, stdout, stderr):
    """Parse the final JSON line emitted by the environment checker."""
    lines = [line for line in str(stdout or "").splitlines() if line.strip()]
    try:
        result = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        result = {}
    if not isinstance(result, dict):
        result = {}
    if returncode != 0:
        result.setdefault("available", False)
        result.setdefault("message", str(stderr or "Policy environment is unavailable").strip())
    return result


def build_resume_inspector_command(project_wsl, venv_path, checkpoint, prepare=False):
    """Build the no-hardware WSL checkpoint resume inspection command."""
    command = [
        "wsl.exe",
        f"{venv_path}/bin/python",
        f"{project_wsl}/scripts/prepare_training_resume.py",
        "--checkpoint",
        checkpoint,
    ]
    if prepare:
        command.append("--prepare")
    return command


def parse_resume_inspector_result(returncode, stdout, stderr):
    """Validate the final JSON report emitted by the resume inspector."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    try:
        report = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        report = {}
    if returncode != 0 or not report.get("resumable"):
        detail = report.get("error") or stderr.strip() or "unknown error"
        raise ValueError(f"Selected checkpoint cannot resume: {detail}")
    return report


def build_training_wsl_command(
    project_wsl, train_bin, train_arguments, log_dir, log_path
):
    """Build the shell pipeline used to run and tee LeRobot training output."""
    quoted_arguments = " ".join(shlex.quote(argument) for argument in train_arguments)
    return [
        "wsl",
        "bash",
        "-c",
        f"set -o pipefail; cd {shlex.quote(project_wsl)} && "
        f"mkdir -p {shlex.quote(log_dir)} && "
        f"{shlex.quote(train_bin)} {quoted_arguments} "
        f"2>&1 | tee {shlex.quote(log_path)}",
    ]


def parse_training_progress_line(line, step, total, loss, sps):
    """Return updated training progress state and display text(s) for one line."""
    stripped = line.strip()
    if not stripped:
        return step, total, loss, sps, []

    display_texts = []
    if "loss:" in stripped.lower():
        match_step = re.search(r"step:\s*(\d+)", stripped, re.IGNORECASE)
        match_loss = re.search(r"loss:\s*([\d.]+)", stripped, re.IGNORECASE)
        if match_loss:
            loss = float(match_loss.group(1))
        if match_step:
            step = int(match_step.group(1))
        loss_text = f"Loss: {loss:.3f}" if loss is not None else "Loss: waiting..."
        display_texts.append(f"Training: {step} / {total} — {loss_text}")

    if "saving checkpoint" in stripped.lower():
        match_checkpoint = re.search(r"checkpoint\s*(\d+)", stripped, re.IGNORECASE)
        checkpoint = match_checkpoint.group(1) if match_checkpoint else "?"
        loss_text = f" — Loss: {loss:.3f}" if loss is not None else ""
        display_texts.append(f"Saving checkpoint {checkpoint}{loss_text}")

    if "%" in stripped and "|" in stripped:
        match_step = re.search(r"(\d+)/(\d+)", stripped)
        match_percent = re.search(r"(\d+)%", stripped)
        match_sps = re.search(r"([\d.]+)step/s", stripped)
        if match_step:
            step = int(match_step.group(1))
            total = int(match_step.group(2))
            percent = match_percent.group(1) if match_percent else "?"
            if match_sps:
                sps = match_sps.group(1)
            loss_text = f"Loss: {loss:.3f}" if loss is not None else "Loss: waiting..."
            sps_text = f" — {sps} steps/s" if sps else ""
            display_texts.append(
                f"Training: {step} / {total} — {percent}%{sps_text} — {loss_text}"
            )

    return step, total, loss, sps, display_texts
