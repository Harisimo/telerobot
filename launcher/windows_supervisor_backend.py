"""Compatibility import for the platform-neutral supervisor adapter."""

from .supervisor_backend import SupervisorBackend


WindowsSupervisorBackend = SupervisorBackend

__all__ = ["WindowsSupervisorBackend"]
