"""Compatibility import for the platform-neutral supervisor adapter."""

try:
    from .supervisor_backend import SupervisorBackend
except ImportError:  # pragma: no cover - direct imports from launcher/.
    from supervisor_backend import SupervisorBackend


WindowsSupervisorBackend = SupervisorBackend

__all__ = ["WindowsSupervisorBackend"]
