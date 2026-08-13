"""Shared caller-owned interlock for maintenance that changes WSL state."""

from __future__ import annotations


def mutation_rejection(server_active: bool, shutdown_in_progress: bool = False) -> str | None:
    """Return the dashboard rejection code, or None when mutation is safe to start."""
    return "server_must_be_stopped" if server_active or shutdown_in_progress else None
