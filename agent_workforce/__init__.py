"""Repository-root import shim for the plugin's scripts package.

Runtime entry points add ``scripts`` to ``sys.path`` directly.  This shim keeps
standard repository-root tooling such as ``python -m unittest discover -s tests``
equally usable without requiring an environment-specific PYTHONPATH.
"""

from pathlib import Path


_IMPLEMENTATION = Path(__file__).resolve().parent.parent / "scripts" / "agent_workforce"
__path__.append(str(_IMPLEMENTATION))

from .service import Workforce, WorkforceError


__all__ = ["Workforce", "WorkforceError"]
