"""Durable role, task, messaging, and handoff primitives for Codex agents."""

from .service import Workforce, WorkforceError

__all__ = ["Workforce", "WorkforceError"]
